"""Where the command starts."""

import sys


def main():
    # Agents wait for their hooks, so this one starts without the rest of stintd.
    if sys.argv[1:2] == ["hook"]:
        from stintd import hook

        return hook.main(sys.argv[2:])
    from stintd import cli

    return cli.main()


if __name__ == "__main__":
    sys.exit(main())
