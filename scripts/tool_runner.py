"""Read-only input probes. No shell, arbitrary programs or write flags."""

from common import *


def main():
    p = parser()
    p.add_argument("--timeout", type=int, default=10)
    p.add_argument("--retries", type=int, default=1)
    p.add_argument("cmd", nargs=argparse.REMAINDER)
    a = p.parse_args()
    w = a.work
    v = inventory(w)
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    require(
        cmd[0] in ("wc", "head", "file", "sha256sum", "cat", "tail", "pdftotext"),
        "unsupported probe",
    )
    args = []
    hs = []
    for x in cmd[1:]:
        if x in ("-l", "-c", "-w", "-b") and cmd[0] in ("wc", "file"):
            args.append(x)
            continue
        src = readable(x)
        require(src.is_relative_to(v["input"]) or src.is_relative_to(w), "outside batch")
        args.append(str(src))
        hs.append(sha(src))
    require(hs, "need input")
    if cmd[0] == "pdftotext":
        require(len(args) == 1, "one PDF")
        args += ["-"]
    for j in range(min(3, max(0, a.retries)) + 1):
        try:
            r = subprocess.run(
                [cmd[0], *args],
                capture_output=True,
                timeout=min(30, max(1, a.timeout)),
                stdin=subprocess.DEVNULL,
            )
            out, err, rc = r.stdout, r.stderr, r.returncode
        except (OSError, subprocess.TimeoutExpired) as e:
            out, err, rc = b"", str(e).encode(), 2
        if not rc:
            break
    for name, b in [("stdout", out), ("stderr", err)]:
        write(w / "probes" / (digest(cmd) + "." + name), b)
    trace(w, "tool_runner", hs, [digest(out), digest(err)], returncode=rc, attempts=j + 1)
    print((out or err).decode(errors="replace")[:400])
    sys.exit(rc)


if __name__ == "__main__":
    run(main)
