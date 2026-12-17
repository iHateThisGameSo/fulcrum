"""Loopback-only local embedding/rerank triage backend and evaluation harness (v0.4.0)."""

from __future__ import annotations

import http.client
import json
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from fulcrum.triage import (
    RuleTriageBackend,
    TriageItem,
    TriageResult,
    _coerce_finite_float,
    actions_compatible,
    extract_action_signature,
    sanitize_untrusted_text,
    tighten_signature,
    validate_triage_result,
)

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_DEFAULT_URGENT_QUERY = (
    "Critical production outage, rollback, zero customer checkouts completing, 502 outage, data loss, security breach, or urgent blocking incident "
    "| Falha critica em producao, fora do ar, clientes nao conseguem finalizar compra, receita zerada, rollback imediato, incidente bloqueante"
)
_DEFAULT_URGENT_QUERIES: tuple[str, ...] = (
    "Production outage, service down, HTTP 500 or 502 or 503 errors rejecting transfers, logins, SAML SSO, or storefront requests, crash, blank page, rollback "
    "| Falha critica em producao, fora do ar, erro 500, rejeitando logins ou pagamentos, tela em branco",
    "Zero customer orders or invoices issuing, database or Redis frozen, checkout stalled, packet loss, key leak, revoke secret, TLS certificate expiring today, double debit "
    "| Clientes nao conseguem comprar, receita zerada, banco ou Redis travou, certificado expira hoje, perda de pacotes, rollback imediato",
)


@dataclass(frozen=True)
class LabeledExample:
    """Labeled synthetic PT/EN evaluation item separated strictly by conversation_id."""

    item: TriageItem
    is_urgent: bool
    expected_group: str
    language: str
    category: str


def _validate_loopback(host: str) -> str:
    clean = host.strip().lower()
    if clean not in LOOPBACK_HOSTS:
        raise ValueError(f"External host forbidden for local triage: {host!r}")
    return clean


def _validate_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"Invalid loopback port: {port!r}")
    return port


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class LoopbackArcClient:
    """Zero-proxy loopback HTTP client for local OpenAI-compatible embed and rerank endpoints."""

    def __init__(
        self,
        *,
        embed_host: str = "127.0.0.1",
        embed_port: int = 8102,
        rerank_host: str = "127.0.0.1",
        rerank_port: int = 8104,
        timeout_s: float = 15.0,
        max_http_batch: int = 16,
    ) -> None:
        self.embed_host = _validate_loopback(embed_host)
        self.embed_port = _validate_port(embed_port)
        self.rerank_host = _validate_loopback(rerank_host)
        self.rerank_port = _validate_port(rerank_port)
        t_val = _coerce_finite_float(timeout_s, "timeout_s")
        self.timeout_s = max(0.2, t_val)
        self.max_http_batch = max(1, min(64, int(max_http_batch)))

    def _post_json(self, host: str, port: int, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
        conn = http.client.HTTPConnection(host, port, timeout=self.timeout_s)
        try:
            conn.request("POST", path, body=body, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("Response exceeded maximum allowed size")
            if resp.status < 200 or resp.status >= 300:
                raise OSError(f"HTTP {resp.status} from local triage endpoint")
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Invalid JSON object from local triage endpoint")
            return data
        finally:
            conn.close()

    def _embed_chunk(self, chunk: Sequence[str]) -> list[list[float]]:
        data = self._post_json(self.embed_host, self.embed_port, "/v1/embeddings", {"input": list(chunk)})
        rows = data.get("data")
        if not isinstance(rows, list) or len(rows) != len(chunk):
            raise ValueError("Malformed embedding response length")
        vectors: list[list[float]] = []
        dim: int | None = None
        for entry in rows:
            if not isinstance(entry, dict) or not isinstance(entry.get("embedding"), list):
                raise ValueError("Malformed embedding vector")
            vec = entry["embedding"]
            if not vec:
                raise ValueError("Empty embedding vector")
            parsed = [_coerce_finite_float(v, "embedding element") for v in vec]
            if dim is None:
                dim = len(parsed)
            elif len(parsed) != dim:
                raise ValueError("Inconsistent embedding dimensionality")
            vectors.append(parsed)
        return vectors

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        all_vectors: list[list[float]] = []
        expected_dim: int | None = None
        for start in range(0, len(texts), self.max_http_batch):
            chunk_vecs = self._embed_chunk(texts[start : start + self.max_http_batch])
            for vec in chunk_vecs:
                if expected_dim is None:
                    expected_dim = len(vec)
                elif len(vec) != expected_dim:
                    raise ValueError("Inconsistent embedding dimensionality across chunks")
            all_vectors.extend(chunk_vecs)
        return all_vectors

    def _rerank_chunk(self, query: str, chunk: Sequence[str]) -> list[float]:
        data = self._post_json(
            self.rerank_host,
            self.rerank_port,
            "/v1/rerank",
            {"query": query, "documents": list(chunk)},
        )
        results = data.get("results")
        if not isinstance(results, list) or len(results) != len(chunk):
            raise ValueError("Malformed rerank results length")
        scores: list[float | None] = [None] * len(chunk)
        for item in results:
            if not isinstance(item, dict):
                raise ValueError("Malformed rerank entry")
            idx = item.get("index")
            if isinstance(idx, bool) or not isinstance(idx, int) or not (0 <= idx < len(chunk)):
                raise ValueError("Invalid rerank index")
            fscore = _coerce_finite_float(item.get("relevance_score"), "relevance_score")
            if fscore < 0.0 or fscore > 1.0:
                raise ValueError("Rerank score outside [0.0, 1.0]")
            scores[idx] = fscore
        if any(s is None for s in scores):
            raise ValueError("Incomplete rerank indices")
        return [float(s) for s in scores]  # type: ignore[arg-type]

    def rerank(self, query: str, documents: Sequence[str]) -> list[float]:
        if not documents:
            return []
        all_scores: list[float] = []
        for start in range(0, len(documents), self.max_http_batch):
            all_scores.extend(self._rerank_chunk(query, documents[start : start + self.max_http_batch]))
        return all_scores


def _classify_urgency(r_score: float, rule_r: TriageResult, threshold: float) -> tuple[bool, float]:
    """Shared deterministic urgency predicate used identically during calibration and evaluation."""
    calibrated = min(1.0, max(rule_r.urgency_score * 0.5, r_score / max(threshold * 1.5, 1e-6)))
    if "ttl_critical" in rule_r.rule_flags or "prod_rollback" in rule_r.rule_flags:
        calibrated = max(calibrated, rule_r.urgency_score)
    is_urgent = (r_score >= threshold) or ("ttl_critical" in rule_r.rule_flags)
    if "urgent_terms" in rule_r.rule_flags and r_score >= threshold * 0.25:
        is_urgent = True
    if "prompt_injection_sanitized" in rule_r.rule_flags and not (
        "ttl_critical" in rule_r.rule_flags or "urgent_terms" in rule_r.rule_flags
    ):
        is_urgent = False
        calibrated = min(calibrated, 0.25)
    score_final = max(calibrated, 0.65) if is_urgent else min(calibrated, 0.55)
    return is_urgent, round(min(1.0, max(0.0, score_final)), 6)


def _cluster_signatures(
    sigs: Sequence[tuple[str, str, str]],
    embeddings: Sequence[Sequence[float]],
    sim_threshold: float,
) -> list[str]:
    """Transitive action-compatible clustering (tightens cluster signatures to prevent bridge merges)."""
    cluster_ids: list[str] = []
    clusters: list[tuple[str, list[tuple[str, str, str]], Sequence[float]]] = []
    for sig, vec in zip(sigs, embeddings, strict=True):
        assigned_idx = -1
        best_sim = -1.0
        for idx, (_cid, member_sigs, anchor_vec) in enumerate(clusters):
            combined = ("general", "any", "general")
            for ms in member_sigs:
                combined = tighten_signature(combined, ms)
            if not actions_compatible(sig, combined) or not all(actions_compatible(sig, ms) for ms in member_sigs):
                continue
            sim = _cosine_similarity(vec, anchor_vec)
            if sim >= sim_threshold and sim > best_sim:
                best_sim = sim
                assigned_idx = idx
        if assigned_idx >= 0:
            cid, member_sigs, _anchor_vec = clusters[assigned_idx]
            member_sigs.append(sig)
            cluster_ids.append(cid)
        else:
            cid = f"arc:{sig[0]}:{sig[1]}:{sig[2]}:{len(clusters)}"
            clusters.append((cid, [sig], vec))
            cluster_ids.append(cid)
    return cluster_ids


class ArcTriageBackend:
    """Combines deterministic rules with local Arc embed/rerank models (zero cloud, zero persistence)."""

    name = "arc-qwen-v1"

    def __init__(
        self,
        client: LoopbackArcClient | None = None,
        *,
        rerank_threshold: float = 0.02281,
        similarity_threshold: float = 0.78,
        urgent_query: str | None = None,
        urgent_queries: Sequence[str] | None = None,
    ) -> None:
        self.client = client or LoopbackArcClient()
        self.rerank_threshold = float(rerank_threshold)
        self.similarity_threshold = float(similarity_threshold)
        if urgent_queries is not None:
            self.urgent_queries: tuple[str, ...] = tuple(urgent_queries) or _DEFAULT_URGENT_QUERIES
        elif urgent_query is not None:
            self.urgent_queries = (urgent_query,)
        else:
            self.urgent_queries = _DEFAULT_URGENT_QUERIES
        self.urgent_query = self.urgent_queries[0]
        self._rules = RuleTriageBackend()

    def _score_urgency(self, texts: Sequence[str]) -> list[float]:
        if not texts:
            return []
        per_query = [self.client.rerank(query, texts) for query in self.urgent_queries]
        return [max(scores) for scores in zip(*per_query, strict=True)]

    def calibrate_threshold(
        self,
        calibration_items: Sequence[LabeledExample],
        *,
        now: float | None = None,
    ) -> tuple[float, float]:
        """Calibrate urgency and grouping thresholds strictly on held-out calibration conversations."""
        if not calibration_items:
            return self.rerank_threshold, self.similarity_threshold
        items = [ex.item for ex in calibration_items]
        rule_results = self._rules.evaluate_batch(items, now=now)
        texts = [sanitize_untrusted_text(it.body)[0] for it in items]
        sigs = [extract_action_signature(t) for t in texts]
        scores = self._score_urgency(texts)
        embeddings = self.client.embed(texts)

        best_thresh = self.rerank_threshold
        best_f1 = -1.0
        urgent_scores = [s for ex, s in zip(calibration_items, scores, strict=True) if ex.is_urgent]
        non_urgent_scores = [s for ex, s in zip(calibration_items, scores, strict=True) if not ex.is_urgent]
        midpoints = []
        if urgent_scores and non_urgent_scores:
            midpoints.append(round((min(urgent_scores) + max(non_urgent_scores)) * 0.5, 6))
        candidates = sorted(
            {round(s * 0.99, 6) for s in scores}
            | set(midpoints)
            | {0.002, 0.005, 0.01, 0.02, 0.05, 0.1}
        )
        for thresh in candidates:
            tp = fp = fn = 0
            for ex, rr, s in zip(calibration_items, rule_results, scores, strict=True):
                pred, _ = _classify_urgency(s, rr, thresh)
                if pred and ex.is_urgent:
                    tp += 1
                elif pred and not ex.is_urgent:
                    fp += 1
                elif not pred and ex.is_urgent:
                    fn += 1
            prec = tp / (tp + fp) if (tp + fp) else 0.0
            rec = tp / (tp + fn) if (tp + fn) else 0.0
            f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
            if f1 > best_f1 or (abs(f1 - best_f1) < 1e-9 and rec >= 0.95 and thresh > best_thresh):
                best_f1 = f1
                best_thresh = thresh
        self.rerank_threshold = best_thresh

        best_sim = self.similarity_threshold
        best_pair_score = -1.0
        for sim_cut in (0.78, 0.82, 0.86, 0.90, 0.93):
            cids = _cluster_signatures(sigs, embeddings, sim_cut)
            same_ok = same_tot = 0
            for i in range(len(cids)):
                for j in range(i + 1, len(cids)):
                    if cids[i] == cids[j]:
                        same_tot += 1
                        if calibration_items[i].expected_group == calibration_items[j].expected_group:
                            same_ok += 1
            prec = (same_ok / same_tot) if same_tot else 0.0
            score = prec * 100.0 + same_ok
            if prec >= 0.95 and score > best_pair_score:
                best_pair_score = score
                best_sim = sim_cut
        self.similarity_threshold = best_sim
        return best_thresh, best_sim

    def evaluate_batch(self, items: Sequence[TriageItem], *, now: float | None = None) -> list[TriageResult]:
        if not items:
            return []
        t0 = time.monotonic()
        rule_results = self._rules.evaluate_batch(items, now=now)
        texts = [sanitize_untrusted_text(it.body)[0] for it in items]
        sigs = [extract_action_signature(t) for t in texts]
        rerank_scores = self._score_urgency(texts)
        embeddings = self.client.embed(texts)
        cluster_ids = _cluster_signatures(sigs, embeddings, self.similarity_threshold)
        del embeddings

        per_item_ms = ((time.monotonic() - t0) * 1000.0) / len(items)
        out: list[TriageResult] = []
        for item, rule_r, r_score, cid in zip(items, rule_results, rerank_scores, cluster_ids, strict=True):
            is_urgent, score_final = _classify_urgency(r_score, rule_r, self.rerank_threshold)
            tier = "urgent" if is_urgent else ("normal" if rule_r.pending_conversation else "low")
            flags = tuple(list(rule_r.rule_flags) + (["arc_rerank_urgent"] if is_urgent else []))
            out.append(
                validate_triage_result(
                    {
                        "message_id": item.message_id,
                        "urgency_score": score_final,
                        "priority_tier": tier,
                        "is_urgent": is_urgent,
                        "pending_conversation": rule_r.pending_conversation,
                        "cluster_id": cid,
                        "rule_flags": flags,
                        "backend": self.name,
                        "latency_ms": per_item_ms,
                    }
                )
            )
        return out


def wilson_ci(successes: int, total: int, z: float = 1.959964) -> tuple[float, float]:
    """Compute 95% Wilson score confidence interval."""
    if isinstance(successes, bool) or isinstance(total, bool) or total < 0 or successes < 0 or successes > total:
        raise ValueError(f"Invalid counts for Wilson CI: successes={successes!r}, total={total!r}")
    if total == 0:
        return (0.0, 0.0)
    p = successes / total
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * total)) / total)) / denom
    return (round(max(0.0, center - half), 4), round(min(1.0, center + half), 4))


def evaluate_predictions(
    examples: Sequence[LabeledExample],
    predictions: Sequence[TriageResult],
    latencies_ms: Sequence[float] | None = None,
) -> dict[str, Any]:
    """Compute urgency recall/precision, pairwise grouping precision, CIs, and latency quantiles."""
    if len(examples) != len(predictions):
        raise ValueError("Mismatched example and prediction counts")
    if [ex.item.message_id for ex in examples] != [p.message_id for p in predictions]:
        raise ValueError("Mismatched message_id ordering between examples and predictions")

    tp = fp = fn = tn = 0
    for ex, pred in zip(examples, predictions, strict=True):
        if pred.is_urgent and ex.is_urgent:
            tp += 1
        elif pred.is_urgent and not ex.is_urgent:
            fp += 1
        elif not pred.is_urgent and ex.is_urgent:
            fn += 1
        else:
            tn += 1

    by_cluster: dict[str, list[str]] = {}
    for ex, pred in zip(examples, predictions, strict=True):
        by_cluster.setdefault(pred.cluster_id, []).append(ex.expected_group)

    same_pairs_total = 0
    same_pairs_correct = 0
    for groups in by_cluster.values():
        n = len(groups)
        if n < 2:
            continue
        for i in range(n):
            for j in range(i + 1, n):
                same_pairs_total += 1
                if groups[i] == groups[j]:
                    same_pairs_correct += 1

    urgent_total = tp + fn
    urgent_recall = (tp / urgent_total) if urgent_total else 0.0
    urgent_precision = (tp / (tp + fp)) if (tp + fp) else 0.0
    grouping_precision = (same_pairs_correct / same_pairs_total) if same_pairs_total else 0.0

    lats = sorted(latencies_ms if latencies_ms is not None else [p.latency_ms for p in predictions])
    p50 = round(lats[len(lats) // 2], 3) if lats else 0.0
    p95 = round(lats[max(0, int(0.95 * (len(lats) - 1)))], 3) if lats else 0.0

    return {
        "total": len(examples),
        "urgent_total": urgent_total,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "urgent_recall": round(urgent_recall, 4),
        "urgent_recall_ci95": wilson_ci(tp, urgent_total),
        "urgent_precision": round(urgent_precision, 4),
        "urgent_precision_ci95": wilson_ci(tp, tp + fp),
        "predicted_same_pairs": same_pairs_total,
        "correct_same_pairs": same_pairs_correct,
        "grouping_precision": round(grouping_precision, 4),
        "grouping_precision_ci95": wilson_ci(same_pairs_correct, same_pairs_total),
        "latency_ms": {"p50": p50, "p95": p95},
    }
