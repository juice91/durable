# eap-observability

OpenTelemetry observability package for EAP.

## URLs in logs

`install_log_url_redaction()` (called by the API's app factory and the worker's start) wraps the process's
log-record factory: the query, fragment and user info of every URL in a record are replaced with `[REDACTED]`,
whichever library logged it, in the arguments, the message and the traceback text. A handler that formats the
exception object itself instead of using the record's `exc_text` is not covered; the OTLP exporter drops exception
text altogether. Paths are left as they are.
