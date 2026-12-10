"""Operations a Bot may propose as cards (design: "Studio operations as cards"): the registry, the card helpers, the
service that assesses a proposal and the entries themselves. Importing this package registers the entries."""

from eap_api.services.operations.agents import AgentPublish
from eap_api.services.operations.architect import ArchitectSetUp
from eap_api.services.operations.knowledge import KbDocumentUpload
from eap_api.services.operations.mcp_servers import McpConnect, McpInstall
from eap_api.services.operations.registry import OPERATIONS
from eap_api.services.operations.runs import RunCancel
from eap_api.services.operations.secrets import SecretDelete, SecretSetTags
from eap_api.services.operations.webhooks import WebhookEnable, WebhookUpdate
from eap_api.services.operations.workflows import WorkflowArchive

for _entry in (AgentPublish(), ArchitectSetUp(), KbDocumentUpload(), McpConnect(), McpInstall(), RunCancel(), SecretDelete(), SecretSetTags(), WebhookEnable(), WebhookUpdate(), WorkflowArchive()):
    if OPERATIONS.get(_entry.id) is None:
        OPERATIONS.register(_entry)
