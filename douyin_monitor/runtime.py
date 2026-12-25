"""Console output must never decide whether a notification gets delivered."""


def safe_print(value: object = "") -> None:
    try:
        try:
            print(value, flush=True)
        except UnicodeEncodeError:
            print(str(value).encode("ascii", errors="replace").decode("ascii"), flush=True)
    except (OSError, ValueError):
        # GUI processes can lack a console and CLI output can be closed at any time.
        pass
