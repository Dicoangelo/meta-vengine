"""ConstraintRank-deduplicated 25% dynamic pin slab and compaction interceptor."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence, Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mlock.crypto import merkle_root, sha256_bytes
from mlock.spec import (
    BudgetPressureError,
    CompactionCertificate,
    MlockLease,
    MlockTamperError,
    escape_boundary_nonce,
    utc_now_iso,
)
from mlock.vault import (
    LosslessPageVault,
    ReconstructedSession,
    VaultEvictionResult,
    format_batch_summary_pointer,
)


def estimate_tokens(text: str) -> int:
    """Deterministic local token estimate (~4 chars/token, min 1 for non-empty)."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def jaccard_similarity(left: AbstractSet[str], right: AbstractSet[str]) -> float:
    """Compute Jaccard similarity between two signature sets."""
    if not left and not right:
        return 0.0
    union = len(left | right)
    if union == 0:
        return 0.0
    return len(left & right) / union


def build_shingle_set(text: str, k: int = 5) -> frozenset[str]:
    """Build token k-shingles suitable as a default constraint signature set."""
    tokens = text.split()
    if not tokens:
        return frozenset()
    if len(tokens) < k:
        return frozenset({" ".join(tokens)})
    return frozenset(" ".join(tokens[i : i + k]) for i in range(len(tokens) - k + 1))


@dataclass
class ContextPage:
    """Unit of context managed across static MLOCK, dynamic pins, and evictable history."""

    page_id: str
    content: str
    tokens: int = 0
    role: str = "evict"
    resource_id: str | None = None
    sig_set: frozenset[str] = field(default_factory=frozenset)
    delta_erank: float = 1.0
    dep_centrality: float = 0.0
    recent_reread_freq: float = 0.0
    age_compactions: int = 0
    pinned: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.tokens <= 0:
            self.tokens = estimate_tokens(self.content)
        if not isinstance(self.sig_set, frozenset):
            self.sig_set = frozenset(self.sig_set)

    def digest(self) -> str:
        """Return SHA-256 hex digest of page content UTF-8 bytes."""
        return sha256_bytes(self.content.encode("utf-8"))


@dataclass
class PinDecision:
    """Outcome returned when attempting to insert a page into DynamicPinSlab."""

    accepted: bool
    page_id: str
    reason: str
    delta_rank: float
    merged_into: str | None = None
    evicted_page_ids: list[str] = field(default_factory=list)


class DynamicPinSlab:
    """ConstraintRank-deduplicated dynamic pin slab capped at a fraction of context.

    Static offset-0 MLOCK bytes are strictly immune from insertion or eviction here.
    """

    def __init__(
        self,
        *,
        max_context_tokens: int = 128000,
        dynamic_pin_max_fraction: float = 0.25,
        w_r: float = 1.0,
        w_d: float = 0.5,
        w_f: float = 0.5,
        dedup_jaccard_threshold: float = 0.90,
        min_age_compactions: int = 2,
        raise_on_budget_pressure: bool = True,
    ) -> None:
        if max_context_tokens <= 0:
            raise ValueError("max_context_tokens must be positive")
        if not (0.0 < dynamic_pin_max_fraction <= 1.0):
            raise ValueError("dynamic_pin_max_fraction must be in (0, 1]")
        self.max_context_tokens = max_context_tokens
        self.dynamic_pin_max_fraction = dynamic_pin_max_fraction
        self.w_r = w_r
        self.w_d = w_d
        self.w_f = w_f
        self.dedup_jaccard_threshold = dedup_jaccard_threshold
        self.min_age_compactions = min_age_compactions
        self.raise_on_budget_pressure = raise_on_budget_pressure
        self._pages: dict[str, ContextPage] = {}

    @property
    def max_tokens(self) -> int:
        return int(self.max_context_tokens * self.dynamic_pin_max_fraction)

    @property
    def used_tokens(self) -> int:
        return sum(page.tokens for page in self._pages.values())

    @property
    def pages(self) -> list[ContextPage]:
        return list(self._pages.values())

    def get(self, page_id: str) -> ContextPage | None:
        return self._pages.get(page_id)

    def utility(self, page: ContextPage) -> float:
        """Compute U(Q_i) = (w_r * delta_erank + w_d * dep_centrality + w_f * recent_reread_freq) / max(tokens, 1)."""
        numerator = (
            self.w_r * page.delta_erank
            + self.w_d * page.dep_centrality
            + self.w_f * page.recent_reread_freq
        )
        return numerator / max(page.tokens, 1)

    def _find_redundant_peer(self, candidate: ContextPage) -> ContextPage | None:
        if not candidate.sig_set:
            return None
        for existing in self._pages.values():
            if existing.page_id == candidate.page_id or not existing.sig_set:
                continue
            if candidate.sig_set.issubset(existing.sig_set):
                return existing
            if jaccard_similarity(candidate.sig_set, existing.sig_set) >= self.dedup_jaccard_threshold:
                return existing
        return None

    def _compute_delta_rank(self, candidate: ContextPage) -> float:
        if not candidate.sig_set:
            return float(candidate.delta_erank)
        covered: set[str] = set()
        for existing in self._pages.values():
            if existing.page_id != candidate.page_id:
                covered.update(existing.sig_set)
        novel = candidate.sig_set - covered
        return len(novel) / len(candidate.sig_set)

    def try_pin(self, page: ContextPage) -> PinDecision:
        """Attempt to pin a page with ConstraintRank deduplication and utility eviction."""
        if page.role == "mlock":
            return PinDecision(
                accepted=True,
                page_id=page.page_id,
                reason="MLOCK_IMMUNE",
                delta_rank=0.0,
            )

        if page.page_id in self._pages:
            existing = self._pages[page.page_id]
            existing.recent_reread_freq += 1.0
            return PinDecision(
                accepted=False,
                page_id=page.page_id,
                reason="CONSTRAINT_REDUNDANT",
                delta_rank=0.0,
                merged_into=existing.page_id,
            )

        redundant = self._find_redundant_peer(page)
        if redundant is not None:
            redundant.recent_reread_freq += 1.0
            return PinDecision(
                accepted=False,
                page_id=page.page_id,
                reason="CONSTRAINT_REDUNDANT",
                delta_rank=0.0,
                merged_into=redundant.page_id,
            )

        delta_rank = self._compute_delta_rank(page)
        projected = self.used_tokens + page.tokens
        evicted_ids: list[str] = []

        if projected > self.max_tokens:
            eligible = [
                p
                for p in self._pages.values()
                if p.age_compactions >= self.min_age_compactions
            ]
            eligible.sort(key=lambda p: (self.utility(p), p.page_id))
            to_evict: list[str] = []
            for victim in eligible:
                if projected <= self.max_tokens:
                    break
                projected -= victim.tokens
                to_evict.append(victim.page_id)

            if projected > self.max_tokens:
                decision = PinDecision(
                    accepted=False,
                    page_id=page.page_id,
                    reason="BUDGET_PRESSURE",
                    delta_rank=delta_rank,
                )
                if self.raise_on_budget_pressure:
                    raise BudgetPressureError(
                        f"BUDGET_PRESSURE: cannot fit page {page.page_id!r} "
                        f"({page.tokens} tok) within {self.max_tokens} tok dynamic slab cap"
                    )
                return decision

            for victim_id in to_evict:
                victim = self._pages.pop(victim_id)
                victim.pinned = False
                evicted_ids.append(victim_id)

        page.pinned = True
        page.role = "dynamic_pin"
        page.delta_erank = delta_rank if page.sig_set else page.delta_erank
        self._pages[page.page_id] = page
        return PinDecision(
            accepted=True,
            page_id=page.page_id,
            reason="PINNED",
            delta_rank=delta_rank,
            evicted_page_ids=evicted_ids,
        )

    def unpin(self, page_id: str) -> ContextPage | None:
        page = self._pages.pop(page_id, None)
        if page is not None:
            page.pinned = False
        return page

    def record_reread(self, page_id: str) -> None:
        if page_id in self._pages:
            self._pages[page_id].recent_reread_freq += 1.0

    def tick_compaction(self) -> None:
        """Advance cooldown age by one compaction cycle for all pinned dynamic pages."""
        for page in self._pages.values():
            page.age_compactions += 1

    def evict_to_fit(self, target_tokens: int | None = None) -> list[ContextPage]:
        """Evict lowest-utility aged pins until used_tokens <= target_tokens."""
        cap = self.max_tokens if target_tokens is None else target_tokens
        if self.used_tokens <= cap:
            return []
        eligible = [
            p
            for p in self._pages.values()
            if p.age_compactions >= self.min_age_compactions
        ]
        eligible.sort(key=lambda p: (self.utility(p), p.page_id))
        evicted: list[ContextPage] = []
        current = self.used_tokens
        for victim in eligible:
            if current <= cap:
                break
            self._pages.pop(victim.page_id, None)
            victim.pinned = False
            current -= victim.tokens
            evicted.append(victim)
        if current > cap and self.raise_on_budget_pressure:
            raise BudgetPressureError(
                f"BUDGET_PRESSURE: dynamic slab holds {current} tok above cap {cap} tok "
                "with no eligible aged pins left"
            )
        return evicted


@dataclass
class CompactionResult:
    """Output bundle from one CompactionInterceptor compaction or wake check."""

    mlock_frame: str
    retained_pages: list[ContextPage]
    evicted_pages: list[ContextPage]
    reanchor_text: str | None
    certificate: CompactionCertificate
    assembled_context: str
    vault_result: VaultEvictionResult | None = None
    fault_pointers: list[str] = field(default_factory=list)


class CompactionInterceptor:
    """Preserves offset-0 MLOCK bytes across context compaction and hibernation wakes."""

    def __init__(
        self,
        lease: MlockLease,
        seed32: bytes,
        key_id: str,
        *,
        dynamic_slab: DynamicPinSlab | None = None,
        cert_log_path: str | Path | None = None,
        vault: LosslessPageVault | None = None,
        max_inline_vault_pointers: int = 16,
        max_vault_pointer_fraction: float = 0.15,
    ) -> None:
        if max_inline_vault_pointers < 0:
            raise ValueError("max_inline_vault_pointers must be >= 0")
        if not (0.0 <= max_vault_pointer_fraction <= 1.0):
            raise ValueError("max_vault_pointer_fraction must be in [0, 1]")
        self.lease = lease
        self.seed32 = seed32
        self.key_id = key_id
        caps = lease.mission_rules.budget_caps
        paging = lease.mission_rules.lifecycle_paging
        if dynamic_slab is not None:
            self.dynamic_slab = dynamic_slab
        else:
            self.dynamic_slab = DynamicPinSlab(
                max_context_tokens=int(caps.get("max_context_tokens", 128000)),
                dynamic_pin_max_fraction=float(caps.get("dynamic_pin_max_fraction", 0.25)),
                dedup_jaccard_threshold=float(paging.get("dedup_jaccard_threshold", 0.90)),
                min_age_compactions=int(paging.get("min_pin_cooldown_compactions", 2)),
            )
        self.cert_log_path = Path(cert_log_path) if cert_log_path is not None else None
        self.vault = vault
        self.max_inline_vault_pointers = max_inline_vault_pointers
        self.max_vault_pointer_fraction = max_vault_pointer_fraction
        self._seq = 0
        self._last_pointer_tokens = 0
        self._proof_index: dict[str, dict[str, Any]] = {}
        self.certificates: list[CompactionCertificate] = []

    def _build_bounded_pointers(
        self,
        vault_result: VaultEvictionResult,
        evicted_tokens: int,
    ) -> list[str]:
        pointers = vault_result.pointers
        if not pointers:
            return []
        total_ptr_tokens = sum(estimate_tokens(ptr) for ptr in pointers)
        if len(pointers) <= self.max_inline_vault_pointers and (
            total_ptr_tokens <= int(evicted_tokens * self.max_vault_pointer_fraction)
            or (evicted_tokens >= 100 and total_ptr_tokens <= max(64, int(evicted_tokens * 0.25)))
        ):
            return list(pointers)

        budget = max(16, int(evicted_tokens * self.max_vault_pointer_fraction))
        summary_reserve = 28
        selected_rev: list[str] = []
        used = 0
        for ptr in reversed(pointers):
            if len(selected_rev) >= self.max_inline_vault_pointers:
                break
            cost = estimate_tokens(ptr)
            if used + cost + summary_reserve > budget:
                break
            selected_rev.append(ptr)
            used += cost
        selected = list(reversed(selected_rev))
        omitted = len(pointers) - len(selected)
        if omitted > 0:
            selected.append(
                format_batch_summary_pointer(
                    vault_result.compaction_seq,
                    len(pointers),
                    omitted,
                    vault_result.merkle_root,
                    vault_result.raw_bytes,
                    vault_result.tokens_evicted,
                )
            )
        return selected

    def fault_page_in(
        self,
        page_sha256: str,
        *,
        proof: dict[str, Any] | None = None,
    ) -> bytes:
        """Restore and verify one evicted page from the attached LosslessPageVault."""
        if self.vault is None:
            raise RuntimeError("No LosslessPageVault attached to CompactionInterceptor")
        resolved_proof = proof if proof is not None else self._proof_index.get(page_sha256)
        return self.vault.page_in(page_sha256, proof=resolved_proof)

    def reconstruct_full_history(
        self,
        active_tail: Sequence[ContextPage | str],
        *,
        expected_original_sha256: str | None = None,
    ) -> ReconstructedSession:
        """Replay all vaulted pages plus active_tail with SHA-256 and Merkle verification."""
        if self.vault is None:
            raise RuntimeError("No LosslessPageVault attached to CompactionInterceptor")
        tail_items: list[str] = [
            page.content if isinstance(page, ContextPage) else page for page in active_tail
        ]
        return self.vault.reconstruct_session(
            self.lease.session_id,
            tail_items,
            expected_original_sha256=expected_original_sha256,
            active_pointer_tokens=self._last_pointer_tokens,
        )

    def build_reanchor(self, *, wake_from_hibernation: bool) -> str:
        """Build single-shot anti-drift re-anchor text referencing lease invariants."""
        reason = "HIBERNATION_WAKE" if wake_from_hibernation else "POST_COMPACTION"
        rules = self.lease.mission_rules
        parts = [
            f"[MLOCK_REANCHOR reason={reason} lease_id={self.lease.lease_id}]",
            f"step0_goal_sha256={self.lease.step0_goal_sha256}",
            f"policy_digest={rules.policy_digest}",
            f"forbidden_paths_ino={','.join(rules.forbidden_paths_ino) or 'none'}",
            f"forbidden_actions={','.join(rules.forbidden_actions) or 'none'}",
            "[/MLOCK_REANCHOR]",
        ]
        return "\n".join(parts)

    def partition_context(self, pages: Sequence[ContextPage]) -> tuple[str, list[ContextPage]]:
        """Return (offset0_mlock_frame, sanitized_evict_pages) with spoofed delimiters escaped."""
        mlock_frame = self.lease.pinned_text
        sanitized: list[ContextPage] = []
        nonce = self.lease.nonce_boundary
        for page in pages:
            if page.role in ("mlock", "reanchor"):
                continue
            safe_content = escape_boundary_nonce(page.content, nonce)
            if safe_content != page.content:
                page = ContextPage(
                    page_id=page.page_id,
                    content=safe_content,
                    tokens=estimate_tokens(safe_content),
                    role=page.role,
                    resource_id=page.resource_id,
                    sig_set=page.sig_set,
                    delta_erank=page.delta_erank,
                    dep_centrality=page.dep_centrality,
                    recent_reread_freq=page.recent_reread_freq,
                    age_compactions=page.age_compactions,
                    pinned=page.pinned,
                    metadata=dict(page.metadata),
                )
            sanitized.append(page)
        return mlock_frame, sanitized

    def _append_cert_log(self, cert: CompactionCertificate) -> None:
        if self.cert_log_path is None:
            return
        self.cert_log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.cert_log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(cert.to_dict(), sort_keys=True) + "\n")

    def compact(
        self,
        pages: Sequence[ContextPage],
        *,
        workspace_state_digest: str = "",
        wake_from_hibernation: bool = False,
        override_post_mlock_frame: str | None = None,
        keep_recent_evict: int = 2,
    ) -> CompactionResult:
        """Execute compaction or wake check, sign CompactionCertificate, and fail closed on tamper."""
        if keep_recent_evict < 0:
            raise ValueError("keep_recent_evict must be >= 0")

        mlock_frame, sanitized_pages = self.partition_context(pages)
        pre_sha = sha256_bytes(mlock_frame.encode("utf-8"))
        mlock_tokens = estimate_tokens(mlock_frame)
        tokens_before = mlock_tokens + sum(p.tokens for p in sanitized_pages)

        self.dynamic_slab.tick_compaction()

        slab_evicted: list[ContextPage] = []
        evict_candidates: list[ContextPage] = []
        slab_pages_by_id = {p.page_id: p for p in self.dynamic_slab.pages}
        pinned_ids_in_slab = set(slab_pages_by_id)

        for page in sanitized_pages:
            if page.pinned or page.role == "dynamic_pin":
                if page.page_id not in pinned_ids_in_slab:
                    decision = self.dynamic_slab.try_pin(page)
                    for victim_id in decision.evicted_page_ids:
                        victim = slab_pages_by_id.pop(victim_id, None)
                        pinned_ids_in_slab.discard(victim_id)
                        if victim is not None:
                            slab_evicted.append(victim)
                    if decision.accepted:
                        pinned_ids_in_slab.add(page.page_id)
                        slab_pages_by_id[page.page_id] = page
                    else:
                        evict_candidates.append(page)
                else:
                    self.dynamic_slab.record_reread(page.page_id)
            else:
                evict_candidates.append(page)

        if self.dynamic_slab.used_tokens > self.dynamic_slab.max_tokens:
            slab_evicted.extend(self.dynamic_slab.evict_to_fit())

        if keep_recent_evict == 0:
            evicted_history = list(evict_candidates)
            retained_history: list[ContextPage] = []
        elif len(evict_candidates) > keep_recent_evict:
            cutoff = len(evict_candidates) - keep_recent_evict
            evicted_history = evict_candidates[:cutoff]
            retained_history = evict_candidates[cutoff:]
        else:
            evicted_history = []
            retained_history = list(evict_candidates)

        evicted_all = slab_evicted + evicted_history
        retained_pins = self.dynamic_slab.pages
        retained_pages = retained_pins + retained_history

        post_mlock_frame = (
            override_post_mlock_frame if override_post_mlock_frame is not None else mlock_frame
        )
        post_sha = sha256_bytes(post_mlock_frame.encode("utf-8"))
        mlock_verified = pre_sha == post_sha
        fail_closed_action = "CONTINUE" if mlock_verified else "ABORT_DISPATCH"

        paging = self.lease.mission_rules.lifecycle_paging
        should_reanchor = mlock_verified and (
            (wake_from_hibernation and bool(paging.get("reanchor_on_wake", True)))
            or (not wake_from_hibernation and bool(paging.get("reanchor_on_compaction", True)))
        )
        reanchor_text = (
            self.build_reanchor(wake_from_hibernation=wake_from_hibernation)
            if should_reanchor
            else None
        )
        reanchor_tokens = estimate_tokens(reanchor_text) if reanchor_text else 0

        evicted_root = merkle_root([p.digest() for p in evicted_all])
        seq = self._seq
        self._seq += 1

        vault_result: VaultEvictionResult | None = None
        bounded_pointers: list[str] = []
        pointer_block: str | None = None
        pointer_tokens = 0
        if mlock_verified and self.vault is not None:
            vault_result = self.vault.page_out(
                self.lease.session_id,
                seq,
                [p.content for p in evicted_all],
            )
            if vault_result.merkle_root != evicted_root:
                raise RuntimeError(
                    "Vault Merkle root diverged from compactor evicted_segment_merkle_root: "
                    f"vault={vault_result.merkle_root} compactor={evicted_root}"
                )
            evicted_root = vault_result.merkle_root
            for page_proof in vault_result.page_proofs:
                self._proof_index[page_proof["page_sha256"]] = page_proof
            evicted_tokens = sum(p.tokens for p in evicted_all)
            bounded_pointers = self._build_bounded_pointers(vault_result, evicted_tokens)
            if bounded_pointers:
                pointer_block = (
                    "[MLOCK_VAULT_POINTERS]\n"
                    + "\n".join(bounded_pointers)
                    + "\n[/MLOCK_VAULT_POINTERS]"
                )
                pointer_tokens = estimate_tokens(pointer_block)
            self._last_pointer_tokens = pointer_tokens

        tokens_after = (
            mlock_tokens
            + reanchor_tokens
            + pointer_tokens
            + sum(p.tokens for p in retained_pages)
        )

        cert = CompactionCertificate(
            cert_id=f"cert-{self.lease.lease_id}-{seq:04d}-{uuid.uuid4().hex[:8]}",
            lease_id=self.lease.lease_id,
            session_id=self.lease.session_id,
            seq=seq,
            pre_mlock_sha256=pre_sha,
            post_mlock_sha256=post_sha,
            mlock_verified=mlock_verified,
            fail_closed_action=fail_closed_action,
            wake_from_hibernation=wake_from_hibernation,
            evicted_segment_merkle_root=evicted_root,
            evicted_page_count=len(evicted_all),
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            dynamic_pins_retained=len(retained_pins),
            dynamic_pins_evicted=len(slab_evicted),
            reanchor_injected=reanchor_text is not None,
            workspace_state_digest=workspace_state_digest,
            timestamp_utc=utc_now_iso(),
        )
        cert.sign(self.seed32, self.key_id)
        self.certificates.append(cert)
        self._append_cert_log(cert)

        if not mlock_verified:
            raise MlockTamperError(
                f"ABORT_DISPATCH: MLOCK SHA-256 mismatch (pre={pre_sha} post={post_sha})",
                certificate=cert,
            )

        body_chunks = [post_mlock_frame]
        if reanchor_text:
            body_chunks.append(reanchor_text + "\n")
        if pointer_block:
            body_chunks.append(pointer_block + "\n")
        for page in retained_pages:
            body_chunks.append(page.content + "\n")
        assembled = "".join(body_chunks)

        return CompactionResult(
            mlock_frame=post_mlock_frame,
            retained_pages=retained_pages,
            evicted_pages=evicted_all,
            reanchor_text=reanchor_text,
            certificate=cert,
            assembled_context=assembled,
            vault_result=vault_result,
            fault_pointers=bounded_pointers,
        )
