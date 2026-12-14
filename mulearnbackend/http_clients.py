"""Every outbound HTTP client production code uses, declared in one place (issue 0022, ADR-006).

settings.py imports this module before config.raise_if_invalid(), so each client's
HTTP_<NAME>_* settings are checked at startup and by manage.py config_check, not on the
client's first use inside a request. Declare a client here, then get it where it is used:

    # here
    declare_client("futuremug", base_url="https://api.futuremug.example")

    # in the code that calls it
    from building_blocks.http import get_client

    response = get_client("futuremug").post("/v1/sso", json=payload)

tests/architecture/test_client_declarations.py fails on a declare_client call anywhere else in
production code. No client is declared yet.
"""
