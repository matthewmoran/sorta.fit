"""Linear Authorization header.

Linear takes a personal API key (``lin_api_...``) as the bare header value
and rejects it with a ``Bearer`` prefix; OAuth access tokens do use
``Bearer``. Kept free of third-party imports so the setup wizard can use it
before the package's dependencies are installed.
"""

PERSONAL_API_KEY_PREFIX = "lin_api_"


def linear_auth_header(token: str) -> str:
    """Return the ``Authorization`` header value for a Linear token.

    A pasted ``Bearer `` prefix is dropped first, so the result is right
    whichever form the user copied.
    """
    token = token.strip()
    if token[:7].lower() == "bearer ":
        token = token[7:].strip()
    if token.startswith(PERSONAL_API_KEY_PREFIX):
        return token
    return f"Bearer {token}"
