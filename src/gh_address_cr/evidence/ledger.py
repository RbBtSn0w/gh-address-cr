from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

_PENDING_EVIDENCE_KEY = "_pending_evidence_records"


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _stable_id(prefix: str, payload: dict[str, Any]) -> str:
    digest = hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


def payload_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class EvidenceRecord:
    record_id: str
    timestamp: str
    session_id: str
    item_id: str
    lease_id: str | None
    agent_id: str
    role: str
    event_type: str
    payload: dict[str, Any]
    payload_hash: str

    @classmethod
    def new(
        cls,
        *,
        session_id: str,
        item_id: str,
        lease_id: str | None,
        agent_id: str,
        role: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        timestamp: str | None = None,
    ) -> "EvidenceRecord":
        normalized_payload = dict(payload or {})
        created_at = timestamp or _utc_now()
        digest = payload_hash(normalized_payload)
        record_id = _stable_id(
            "ev",
            {
                "timestamp": created_at,
                "session_id": session_id,
                "item_id": item_id,
                "lease_id": lease_id,
                "agent_id": agent_id,
                "role": role,
                "event_type": event_type,
                "payload_hash": digest,
            },
        )
        return cls(
            record_id=record_id,
            timestamp=created_at,
            session_id=session_id,
            item_id=item_id,
            lease_id=lease_id,
            agent_id=agent_id,
            role=role,
            event_type=event_type,
            payload=normalized_payload,
            payload_hash=digest,
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "timestamp": self.timestamp,
            "session_id": self.session_id,
            "item_id": self.item_id,
            "lease_id": self.lease_id,
            "agent_id": self.agent_id,
            "role": self.role,
            "event_type": self.event_type,
            "payload": self.payload,
            "payload_hash": self.payload_hash,
        }

    @classmethod
    def from_json(cls, value: dict[str, Any]) -> "EvidenceRecord":
        return cls(
            record_id=str(value["record_id"]),
            timestamp=str(value["timestamp"]),
            session_id=str(value["session_id"]),
            item_id=str(value["item_id"]),
            lease_id=value.get("lease_id"),
            agent_id=str(value["agent_id"]),
            role=str(value["role"]),
            event_type=str(value["event_type"]),
            payload=dict(value.get("payload") or {}),
            payload_hash=str(value["payload_hash"]),
        )


@dataclass(frozen=True)
class SideEffectAttempt:
    attempt_id: str
    session_id: str
    item_id: str
    side_effect_type: str
    idempotency_key: str
    status: str
    retry_count: int
    backoff_until: str | None = None
    last_error: str | None = None
    external_url: str | None = None
    reply_body_sha256: str | None = None
    request_not_sent: bool = False

    @classmethod
    def new(
        cls,
        *,
        session_id: str,
        item_id: str,
        side_effect_type: str,
        idempotency_key: str,
        status: str,
        retry_count: int = 0,
        backoff_until: str | None = None,
        last_error: str | None = None,
        external_url: str | None = None,
        timestamp: str | None = None,
        reply_body_sha256: str | None = None,
        request_not_sent: bool = False,
    ) -> "SideEffectAttempt":
        attempt_id = _stable_id(
            "attempt",
            {
                "timestamp": timestamp or _utc_now(),
                "session_id": session_id,
                "item_id": item_id,
                "side_effect_type": side_effect_type,
                "idempotency_key": idempotency_key,
                "status": status,
                "retry_count": retry_count,
                "backoff_until": backoff_until,
                "last_error": last_error,
                "external_url": external_url,
                **({"reply_body_sha256": reply_body_sha256} if reply_body_sha256 else {}),
                **({"request_not_sent": True} if request_not_sent else {}),
            },
        )
        return cls(
            attempt_id=attempt_id,
            session_id=session_id,
            item_id=item_id,
            side_effect_type=side_effect_type,
            idempotency_key=idempotency_key,
            status=status,
            retry_count=retry_count,
            backoff_until=backoff_until,
            last_error=last_error,
            external_url=external_url,
            reply_body_sha256=reply_body_sha256,
            request_not_sent=request_not_sent,
        )

    @property
    def outbox_error_type(self) -> str | None:
        if self.status != "failed":
            return None
        return "reconciled_no_effect" if self.request_not_sent else "external_error"

    def to_json(self) -> dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "session_id": self.session_id,
            "item_id": self.item_id,
            "side_effect_type": self.side_effect_type,
            "idempotency_key": self.idempotency_key,
            "status": self.status,
            "retry_count": self.retry_count,
            "backoff_until": self.backoff_until,
            "last_error": self.last_error,
            "external_url": self.external_url,
            **({"reply_body_sha256": self.reply_body_sha256} if self.reply_body_sha256 else {}),
            **({"request_not_sent": True} if self.request_not_sent else {}),
        }

    @classmethod
    def from_json(cls, value: dict[str, Any]) -> "SideEffectAttempt":
        return cls(
            attempt_id=str(value["attempt_id"]),
            session_id=str(value["session_id"]),
            item_id=str(value["item_id"]),
            side_effect_type=str(value["side_effect_type"]),
            idempotency_key=str(value["idempotency_key"]),
            status=str(value["status"]),
            retry_count=int(value.get("retry_count", 0)),
            backoff_until=value.get("backoff_until"),
            last_error=value.get("last_error"),
            external_url=value.get("external_url"),
            reply_body_sha256=value.get("reply_body_sha256"),
            request_not_sent=value.get("request_not_sent") is True,
        )


class EvidenceLedger:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _iter_records(self) -> Iterator[tuple[int, str]]:
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                stripped = line.strip()
                if stripped:
                    yield line_number, stripped

    @staticmethod
    def _record_from_line(line_number: int, line: str) -> EvidenceRecord:
        try:
            return EvidenceRecord.from_json(json.loads(line))
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid evidence ledger row {line_number}: {exc}") from exc

    def append(self, record: EvidenceRecord) -> EvidenceRecord:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record.to_json(), ensure_ascii=False, sort_keys=True, separators=(",", ":")))
            handle.write("\n")
        return record

    def append_event(
        self,
        *,
        session_id: str,
        item_id: str,
        lease_id: str | None,
        agent_id: str,
        role: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        timestamp: str | None = None,
    ) -> EvidenceRecord:
        return self.append(
            EvidenceRecord.new(
                session_id=session_id,
                item_id=item_id,
                lease_id=lease_id,
                agent_id=agent_id,
                role=role,
                event_type=event_type,
                payload=payload or {},
                timestamp=timestamp,
            )
        )

    def load(self, *, event_type: str | None = None) -> list[EvidenceRecord]:
        records: list[EvidenceRecord] = []
        for line_number, line in self._iter_records():
            record = self._record_from_line(line_number, line)
            if event_type is None or record.event_type == event_type:
                records.append(record)
        return records

    def record_lease_event(
        self,
        *,
        event_type: str,
        session_id: str,
        item_id: str,
        lease_id: str,
        agent_id: str,
        role: str,
        reason: str,
        timestamp: str | None = None,
    ) -> EvidenceRecord:
        return self.append_event(
            session_id=session_id,
            item_id=item_id,
            lease_id=lease_id,
            agent_id=agent_id,
            role=role,
            event_type=event_type,
            payload={"reason": reason},
            timestamp=timestamp,
        )

    def record_side_effect_attempt(
        self,
        *,
        attempt: SideEffectAttempt,
        lease_id: str | None,
        agent_id: str,
        role: str = "publisher",
        timestamp: str | None = None,
    ) -> EvidenceRecord:
        return self.append_event(
            session_id=attempt.session_id,
            item_id=attempt.item_id,
            lease_id=lease_id,
            agent_id=agent_id,
            role=role,
            event_type="side_effect_attempt",
            payload=attempt.to_json(),
            timestamp=timestamp,
        )


class SessionEvidenceLedger(EvidenceLedger):
    """Buffer evidence on a loaded session until its canonical transaction commits."""

    def __init__(
        self,
        path: str | Path,
        session: dict[str, Any],
        *,
        flush: Callable[[list[dict[str, Any]]], None] | None = None,
        canonical: Callable[[], list[dict[str, Any]]] | None = None,
    ):
        super().__init__(path)
        self.session = session
        self.flush = flush
        self.canonical = canonical

    def load(self, *, event_type: str | None = None) -> list[EvidenceRecord]:
        """Committed canonical evidence plus this session's uncommitted buffer.

        ``evidence.jsonl`` is a rebuildable projection and is never read back as
        input, so a stale or edited projection cannot change runtime decisions.
        """
        if self.canonical is None:
            raise ValueError("A session ledger requires its canonical evidence source to load records.")
        rows = [*self.canonical(), *(self.session.get(_PENDING_EVIDENCE_KEY) or [])]
        records = [self._record_from_line(index, json.dumps(row)) for index, row in enumerate(rows, start=1)]
        return [record for record in records if event_type is None or record.event_type == event_type]

    def append(self, record: EvidenceRecord) -> EvidenceRecord:
        pending = self.session.setdefault(_PENDING_EVIDENCE_KEY, [])
        if not isinstance(pending, list):
            raise ValueError("Session pending evidence must be a list.")
        pending.append(record.to_json())
        return record

    def record_side_effect_attempt(
        self,
        *,
        attempt: SideEffectAttempt,
        lease_id: str | None,
        agent_id: str,
        role: str = "publisher",
        timestamp: str | None = None,
    ) -> EvidenceRecord:
        record = super().record_side_effect_attempt(
            attempt=attempt,
            lease_id=lease_id,
            agent_id=agent_id,
            role=role,
            timestamp=timestamp,
        )
        if self.flush is not None:
            pending = self.session.get(_PENDING_EVIDENCE_KEY)
            if not isinstance(pending, list) or not pending:
                raise ValueError("Side-effect evidence was not buffered.")
            self.flush([dict(pending.pop())])
            if not pending:
                self.session.pop(_PENDING_EVIDENCE_KEY, None)
        return record


def take_pending_evidence(session: dict[str, Any]) -> list[dict[str, Any]]:
    pending = session.pop(_PENDING_EVIDENCE_KEY, [])
    if not isinstance(pending, list):
        raise ValueError("Session pending evidence must be a list.")
    return [dict(record) for record in pending if isinstance(record, dict)]


def record_new_item_observations(
    session: dict[str, Any],
    previous_item_ids: set[str],
    *,
    timestamp: str | None = None,
) -> None:
    """Buffer one exact runtime-observation event for each newly discovered item."""
    items = session.get("items")
    if not isinstance(items, dict):
        return
    ledger = SessionEvidenceLedger(session.get("ledger_path") or ".", session)
    for item_id in sorted(set(map(str, items)) - previous_item_ids):
        item = items.get(item_id)
        if not isinstance(item, dict):
            continue
        item_kind = str(item.get("item_kind") or "")
        if item_kind not in {"github_thread", "local_finding"}:
            continue
        ledger.append_event(
            session_id=str(session.get("session_id") or ""),
            item_id=item_id,
            lease_id=None,
            agent_id="gh-address-cr-runtime",
            role="intake",
            event_type="finding_observed",
            payload={"item_kind": item_kind, "source": str(item.get("source") or "unknown")},
            timestamp=timestamp,
        )
