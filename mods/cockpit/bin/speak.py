#!/usr/bin/env python3
"""Read text from stdin and speak it through an OpenAI-compatible /v1/audio/speech endpoint, playing the audio as it streams.

The cockpit mod runs this for the SUMMARY section's read button. Standard library only, so any python3 runs it.
It asks for response_format=pcm (16-bit mono), reads the sample rate from the X-Sample-Rate header (24000 if absent),
and pipes the stream into the player, `{rate}` in its command replaced by that rate. SIGTERM stops the playback at
once; the player also dies with this process (PR_SET_PDEATHSIG) should it be killed outright.

Exit codes: 0 done or stopped, 2 the endpoint failed or could not be reached, 3 the player could not start.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import urllib.error
import urllib.request


def die_with_parent() -> None:
    """In the player's child process: take SIGTERM when this script dies, however it dies (Linux only)."""
    try:
        import ctypes

        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except Exception:  # noqa: BLE001 - not Linux, or no libc: the player then stops at the pipe's end
        pass


def request(args: argparse.Namespace, text: str, voice: str | None):
    body = {"model": args.model, "input": text, "response_format": "pcm", "speed": args.speed}
    if voice:
        body["voice"] = voice
    req = urllib.request.Request(args.url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=args.timeout)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--url", default="http://127.0.0.1:8080/v1/audio/speech")
    p.add_argument("--model", default="kokoro")
    p.add_argument("--voice", default="")
    p.add_argument("--speed", type=float, default=1.0)
    p.add_argument("--player", default="pw-play --raw --format s16 --rate {rate} --channels 1 -")
    p.add_argument("--timeout", type=float, default=120.0, help="seconds to wait for the endpoint (a cold model load)")
    args = p.parse_args(argv)
    print(os.getpid(), flush=True)  # the cockpit's stop button kills this pid

    text = sys.stdin.read().strip()
    if not text:
        return 0

    try:
        try:
            resp = request(args, text, args.voice or None)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            if e.code == 400 and args.voice and "voice" in detail:
                # a voice of another model: speak anyway, with this model's default voice
                print(f"voice {args.voice!r} is not one of {args.model}'s; its default voice speaks", file=sys.stderr)
                resp = request(args, text, None)
            else:
                raise
    except urllib.error.HTTPError as e:
        print(f"TTS endpoint answered {e.code}: {e.read().decode(errors='replace')[:300]}", file=sys.stderr)
        return 2
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        print(f"TTS endpoint {args.url} unreachable: {getattr(e, 'reason', e)}", file=sys.stderr)
        return 2

    rate = resp.headers.get("X-Sample-Rate") or "24000"
    cmd = [part.replace("{rate}", rate) for part in shlex.split(args.player)]
    try:
        player = subprocess.Popen(cmd, stdin=subprocess.PIPE, preexec_fn=die_with_parent)
    except OSError as e:
        print(f"player {cmd[0]!r} could not start: {e}", file=sys.stderr)
        return 3

    def stop(_signum, _frame):
        player.kill()
        os._exit(0)  # at once, without flushing the pipe to the player just killed

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while chunk := resp.read1(16384):
            player.stdin.write(chunk)
            player.stdin.flush()
        player.stdin.close()
    except (BrokenPipeError, ConnectionError, TimeoutError) as e:
        if not isinstance(e, BrokenPipeError):
            print(f"stream broke off: {e}", file=sys.stderr)
        player.kill()
    return 0 if player.wait() in (0, -signal.SIGKILL, -signal.SIGTERM) else 3


if __name__ == "__main__":
    sys.exit(main())
