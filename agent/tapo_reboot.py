#!/usr/bin/env python3
"""Asks a Tapo camera to restart itself over the local network.

Uses pytapo, an unofficial library, so it runs in its own process and virtual
environment: if it breaks, picture-taking is not affected. Reads
{"host", "user", "password", "cloud_password"} as JSON on standard input, so
the passwords never appear in the process list. Prints one line of result.
"""
import json
import sys


def main():
    c = json.load(sys.stdin)
    from pytapo import Tapo
    attempts = [(c["user"], c["password"])]
    if c.get("cloud_password"):
        attempts.append(("admin", c["cloud_password"]))
    error = None
    for user, password in attempts:
        try:
            Tapo(c["host"], user, password, c.get("cloud_password", "")).reboot()
            print("ok")
            return 0
        except Exception as exc:
            error = type(exc).__name__   # the message may contain credentials
    print(f"camera refused ({error})")
    return 1


if __name__ == "__main__":
    sys.exit(main())
