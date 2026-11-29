"""Administrative coordinator commands exposed through execsnap."""
import json
import os
from pathlib import Path
import secrets

from coordination import name, snapshot_identity
from coordinator_api import Client
from execsnap_service import load_token


def create_token(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(secrets.token_urlsafe(48) + "\n")
        output.flush()
        os.fsync(output.fileno())


def register(sub, engine):
    token = sub.add_parser("cluster-token-create")
    token.add_argument("path", type=Path)
    token.set_defaults(fn=lambda args: create_token(args.path))

    def execute(args):
        client = Client(args.url, load_token(args.token_file), ca_file=args.ca_file)
        action = args.action
        if action == "cluster-node-add":
            if not args.node_token_file.exists():
                create_token(args.node_token_file)
            body = {"node": args.node, "token": load_token(args.node_token_file),
                    "capacity": args.capacity, "labels": json.loads(args.labels)}
            result = client.request("POST", "/v1/nodes", body)
        elif action == "cluster-submit":
            ref = engine.read_ref(args.snapshot)
            request = {"snapshot": args.snapshot, "identity": snapshot_identity(ref), "run": args.run,
                       "labels": json.loads(args.labels)}
            if args.node:
                request["node"] = args.node
            result = client.request("POST", "/v1/jobs", {"request": request, "key": args.key or args.run})
        elif action == "cluster-checkpoint":
            result = client.request("POST", "/v1/checkpoints",
                                    {"name": args.name, "jobs": args.jobs, "key": args.key or args.name,
                                     "timeout": args.timeout})
        elif action in ('cluster-branch', 'cluster-rollback'):
            result = client.request('POST', '/v1/recoveries',
                                    {'checkpoint': args.checkpoint, 'name': args.name,
                                     'mode': 'branch' if action == 'cluster-branch' else 'rollback',
                                     'key': args.key or args.name, 'timeout': args.timeout})
        elif action == 'cluster-recoveries':
            result = client.request('GET', '/v1/recoveries')
        elif action == 'cluster-recovery-status':
            result = client.request('GET', f'/v1/recoveries/{name(args.recovery)}')
        elif action == 'cluster-recovery-cancel':
            result = client.request('POST', f'/v1/recoveries/{name(args.recovery)}/abort', {})
        elif action == "cluster-checkpoints":
            result = client.request("GET", "/v1/checkpoints")
        elif action in ("cluster-checkpoint-status", "cluster-checkpoint-manifest"):
            result = client.request("GET", f"/v1/checkpoints/{name(args.checkpoint)}")
            if action == "cluster-checkpoint-manifest":
                if result["state"] != "committed" or result["manifest"] is None:
                    raise ValueError("a complete checkpoint manifest requires a committed barrier")
                result = {"manifest": result["manifest"], "sha256": result["manifest_hash"]}
                if args.output is not None:
                    args.output.parent.mkdir(parents=True, exist_ok=True)
                    engine.write_runtime(args.output, result, exclusive=True)
        elif action == "cluster-checkpoint-abort":
            result = client.request("POST", f"/v1/checkpoints/{name(args.checkpoint)}/abort", {})
        elif action in ("cluster-nodes", "cluster-jobs"):
            result = client.request("GET", "/v1/" + ("nodes" if action == "cluster-nodes" else "jobs"))
        elif action == "cluster-history":
            result = client.request("GET", f"/v1/jobs/{name(args.job)}/history")
        elif action in ("cluster-cancel", "cluster-fence"):
            operation = "cancel" if action == "cluster-cancel" else "fence"
            body = {"confirmed_stopped": True} if operation == "fence" else {}
            result = client.request("POST", f"/v1/jobs/{name(args.job)}/{operation}", body)
        else:
            result = client.request("POST", f"/v1/nodes/{name(args.node)}/enabled",
                                    {"enabled": action == "cluster-enable"})
        print(json.dumps(result, indent=2))

    for action in ("cluster-node-add", "cluster-submit", "cluster-nodes", "cluster-jobs",
                   "cluster-history", "cluster-cancel", "cluster-fence", "cluster-drain", "cluster-enable",
                   "cluster-checkpoint", "cluster-checkpoints", "cluster-checkpoint-status",
                   "cluster-checkpoint-manifest", "cluster-checkpoint-abort",
                   'cluster-branch', 'cluster-rollback', 'cluster-recoveries',
                   'cluster-recovery-status', 'cluster-recovery-cancel'):
        parser = sub.add_parser(action)
        parser.add_argument("--url", required=True)
        parser.add_argument("--token-file", type=Path, required=True)
        parser.add_argument('--ca-file', type=Path, help='trusted coordinator CA certificate')
        if action in ('cluster-branch', 'cluster-rollback'):
            parser.add_argument('checkpoint')
            parser.add_argument('name')
            parser.add_argument('--key')
            parser.add_argument('--timeout', type=int, default=120)
        elif action in ('cluster-recovery-status', 'cluster-recovery-cancel'):
            parser.add_argument('recovery')
        if action == "cluster-checkpoint":
            parser.add_argument("name")
            parser.add_argument("jobs", nargs="+")
            parser.add_argument("--key")
            parser.add_argument("--timeout", type=int, default=120)
        elif action in ("cluster-checkpoint-status", "cluster-checkpoint-manifest", "cluster-checkpoint-abort"):
            parser.add_argument("checkpoint")
            if action == "cluster-checkpoint-manifest":
                parser.add_argument("--output", type=Path)
        if action in ("cluster-node-add", "cluster-drain", "cluster-enable"):
            parser.add_argument("node")
        if action == "cluster-node-add":
            parser.add_argument("--node-token-file", type=Path, required=True)
            parser.add_argument("--capacity", type=int, default=1)
            parser.add_argument("--labels", default="{}")
        elif action == "cluster-submit":
            parser.add_argument("snapshot")
            parser.add_argument("run")
            parser.add_argument("--key")
            parser.add_argument("--labels", default="{}")
            parser.add_argument("--node")
        elif action in ("cluster-history", "cluster-cancel", "cluster-fence"):
            parser.add_argument("job")
            if action == "cluster-fence":
                parser.add_argument("--confirmed-stopped", required=True, action="store_true")
        parser.set_defaults(fn=execute)
