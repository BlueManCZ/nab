import logging
import sys

from nab.install import COMMANDS


def main() -> int:
    if len(sys.argv) == 2 and (command := COMMANDS.get(sys.argv[1])) is not None:
        return command()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    from nab.application import NabApplication

    app = NabApplication()
    return app.run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
