"""Print the persistent identity used by project-peer routing."""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.core.host_resource_lock import HostResourceBusy
from src.services.remote_instance_identity import RemoteInstanceIdentity


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    peer = commands.add_parser("peer-id", help="显示本机项目路由实例 ID")
    peer.add_argument("--app-dir", type=Path, default=Path(__file__).resolve().parents[1])
    peer.add_argument("--slot", type=int, default=1)
    args = parser.parse_args(argv)
    identity = RemoteInstanceIdentity(args.app_dir, slot=args.slot)
    try:
        print(identity.instance_id)
    finally:
        identity.close()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (HostResourceBusy, OSError, ValueError) as error:
        print(f"读取项目路由实例 ID 失败：{error}", file=sys.stderr)
        raise SystemExit(1)
