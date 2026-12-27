import sys


class Logger:
    """Colored console output."""

    COLORS = {
        "red": "\033[0;31m",
        "green": "\033[0;32m",
        "yellow": "\033[1;33m",
        "blue": "\033[0;34m",
        "cyan": "\033[0;36m",
        "bold": "\033[1m",
        "reset": "\033[0m",
    }

    @classmethod
    def _c(cls, name: str, stream=None) -> str:
        return cls.COLORS[name] if (stream or sys.stdout).isatty() else ""

    @classmethod
    def _line(cls, text: str):
        """Print a line in one write. On a terminal it first clears a progress
        line, which another thread may be drawing."""
        clear = "\r\033[K" if sys.stdout.isatty() else ""
        sys.stdout.write(f"{clear}{text}\n")

    @classmethod
    def info(cls, msg: str):
        cls._line(f"{cls._c('blue')}[INFO]{cls._c('reset')}  {msg}")

    @classmethod
    def ok(cls, msg: str):
        cls._line(f"{cls._c('green')}[  OK]{cls._c('reset')}  {msg}")

    @classmethod
    def warn_line(cls, msg: str) -> str:
        """The warn line as printed, for callers that manage the terminal line themselves."""
        return f"{cls._c('yellow')}[WARN]{cls._c('reset')}  {msg}"

    @classmethod
    def warn(cls, msg: str):
        cls._line(cls.warn_line(msg))

    @classmethod
    def error(cls, msg: str):
        # Color keyed to stderr's tty-ness — this line goes to stderr,
        # so `2>log` must not capture ANSI codes.
        red, reset = cls._c("red", sys.stderr), cls._c("reset", sys.stderr)
        print(f"{red}[ ERR]{reset}  {msg}", file=sys.stderr)

    @classmethod
    def blank(cls):
        print()

    @classmethod
    def step(cls, msg: str):
        print(f"\n{cls._c('cyan')}{cls._c('bold')}── {msg} ──{cls._c('reset')}")

    @classmethod
    def section_text(cls, msg: str) -> str:
        """A heading with blank lines around it, for output that is grouped into sections."""
        return f"\n\n{cls._c('cyan')}{cls._c('bold')}── {msg} ──{cls._c('reset')}\n\n"

    @classmethod
    def section(cls, msg: str):
        print(cls.section_text(msg), end="")

    @classmethod
    def banner(cls, msg: str):
        b, c, r = cls._c("bold"), cls._c("cyan"), cls._c("reset")
        print(f"\n{b}{c}╔{'═' * 62}╗{r}")
        print(f"{b}{c}║  {msg:<60s}║{r}")
        print(f"{b}{c}╚{'═' * 62}╝{r}\n")


log = Logger
