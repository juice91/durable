"""The one way a conversion refuses a file: a fixed code. Never the file's text."""

ERROR_CODES = frozenset({
    "too_large", "not_utf8", "parse_failed", "too_deep", "too_many_nodes", "aliases_refused", "unknown_format",
    "not_a_workflow", "empty_workflow", "conversion_failed",
})


class ImportRejected(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code
