"""Submit jobs to ClaudeRunner from a project.

    python submit.py status
    python submit.py submit <channel|auto> <project> <file> [--name NAME]
    python submit.py claim <channel> <project>
    python submit.py release <channel> <project> [--force]

Exit codes: 0 ok, 1 error, 2 channel busy (owned by another project).
"""
import argparse
import sys

from claude_runner import client


def main(argv=None):
    parser = argparse.ArgumentParser(description="ClaudeRunner job submission")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status", help="show channel owners and queue sizes")
    p = sub.add_parser("submit", help="queue a job file")
    p.add_argument("channel", help="channel name, or 'auto' to use this project's channel / the first free one")
    p.add_argument("project")
    p.add_argument("file")
    p.add_argument("--name", help="job file name inside the channel (default: source file name)")
    p = sub.add_parser("claim", help="reserve a channel for a project")
    p.add_argument("channel")
    p.add_argument("project")
    p = sub.add_parser("release", help="release a channel this project owns")
    p.add_argument("channel")
    p.add_argument("project")
    p.add_argument("--force", action="store_true", help="release even if another project owns it")
    args = parser.parse_args(argv)

    try:
        if args.action == "status":
            for row in client.status():
                print(f"{row['channel']:<10} {('locked by ' + row['owner']) if row['owner'] else 'free':<32} pending: {row['pending']}")
        elif args.action == "submit":
            channel, path = client.submit(args.channel, args.project, args.file, args.name)
            print(f"queued on {channel}: {path}")
        elif args.action == "claim":
            print(f"claimed {client.claim(args.channel, args.project)} for {args.project}")
        elif args.action == "release":
            released = client.release(args.channel, args.project, force=args.force)
            print("released" if released else "channel was not locked")
    except client.ChannelBusy as e:
        print(f"BLOCKED: {e}", file=sys.stderr)
        return 2
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
