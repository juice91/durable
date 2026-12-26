# Makes conformance/conftest.py import as `conformance.conftest`: tests/deploy and tests/recovery import a bare
# `conftest`, which a second bare conftest in the same pytest session would shadow.
