"""Provider-neutral knowledge-base source sync: the adapter protocol, budgets, errors and a fake."""

from eap_kb_sources.adapter import (
    ConnectionCheck,
    ConnectionSnapshot,
    DocumentPolicy,
    DocumentState,
    EntityRef,
    LedgerDocument,
    SecretResolver,
    SegmentCounters,
    SourceAdapter,
    SourceStoreFacade,
    SyncSegmentRequest,
    SyncSegmentResult,
    document_key,
    shared_document_key,
)
from eap_kb_sources.budget import Budget, DailyBudget, TokenBucket
from eap_kb_sources.errors import ERROR_CODES, BudgetExhausted, SourceError, error_entry
from eap_kb_sources.registry import AdapterInfo, DuplicateAdapterError, adapter_for, list_adapters, register_adapter

__all__ = [
    "Budget", "BudgetExhausted", "ConnectionCheck", "ConnectionSnapshot", "DailyBudget", "DocumentPolicy",
    "DocumentState", "EntityRef", "LedgerDocument", "ERROR_CODES", "SecretResolver", "SegmentCounters", "SourceAdapter", "SourceError",
    "SourceStoreFacade", "SyncSegmentRequest", "SyncSegmentResult", "TokenBucket", "adapter_for",
    "document_key", "shared_document_key", "error_entry", "register_adapter", "list_adapters", "AdapterInfo", "DuplicateAdapterError",
]
