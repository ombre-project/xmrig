#!/usr/bin/env python3.15
# /// script
# requires-python = ">=3.15"
# dependencies = []
# ///
# The private Ombre testnet that ombre-xmrig's checks mine on, and the programs they start. Standard library only;
# needs Python 3.15 or newer. The checks import it; run on its own, it builds the chain.
#
# The chain (build/testnet-chain, made once by build_chain, then copied by every check that mines):
#   block 1   the synthetic testnet claims block of Ombre's utils/ombre/block1.py: 9,004 outputs whose transaction
#             hash is testnet's BLOCK1_CLAIMS_TX_HASH, mined through ombred's calc_pow RPC. Four of the claims
#             belong to test wallets whose private keys are public (block1.py's synthetic_testnet_keys).
# The chain ends at block 1, so every check starts from the same state; the miner adds blocks to a copy.
# chain.json records block 1 and the test wallets. It takes Ombre's programs from <Ombre source>/build/release/bin
# and block1.py from <Ombre source>.
#
# Daemon starts ombred, offline, on a copy of that chain; Miner starts ombre-xmrig with a config file;
# StratumPool is a small stratum pool that hands out jobs and checks every share with ombred's calc_pow RPC.
# All of them listen on, or connect to, free ports of 127.0.0.1 only and stop when their `with` block ends.
#
# Build the chain on its own, from ombre-xmrig's source folder:
#   python3.15 tests/ombre/ombre_testnet.py --ombre <Ombre source folder>
#   (or: uv run --python 3.15 tests/ombre/ombre_testnet.py --ombre <Ombre source folder>)
import sys
if sys.version_info < (3, 15):
    sys.exit(f"This script needs Python 3.15 or newer; this is Python {sys.version.split()[0]}.")
import argparse, importlib.util, json, os, shutil, signal, socket, socketserver, subprocess, threading, time
import urllib.request
from pathlib import Path

CHAIN = Path("build/testnet-chain")
MINER = Path("build/ombre-xmrig")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def read_varint(data: bytes, i: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = data[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, i
        shift += 7


def header_fields(blob: bytes) -> tuple[int, int]:
    """(major version, offset of the 4-byte nonce) of a block or hashing blob: the nonce follows the major and minor
    versions, the timestamp (all varints) and the 32-byte hash of the previous block."""
    major, i = read_varint(blob, 0)
    _, i = read_varint(blob, i)
    _, i = read_varint(blob, i)
    return major, i + 32


def load_block1(ombre: Path):
    spec = importlib.util.spec_from_file_location("block1", ombre / "utils" / "ombre" / "block1.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def json_rpc(url: str, method: str, params=None, timeout: float = 600):
    body = json.dumps({"jsonrpc": "2.0", "id": "0", "method": method, "params": params or {}}).encode()
    req = urllib.request.Request(f"http://{url}/json_rpc", body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        reply = json.load(r)
    if "error" in reply:
        raise RuntimeError(f"{method}: {reply['error']}")
    return reply["result"]


def wait_rpc(url: str, method: str, proc: subprocess.Popen, seconds: float = 300):
    end = time.monotonic() + seconds
    while True:
        try:
            return json_rpc(url, method, timeout=10)
        except Exception:
            if proc.poll() is not None:
                raise RuntimeError(f"{method}: the program ended with exit code {proc.returncode}")
            if time.monotonic() > end:
                raise
            time.sleep(1)


class Program:
    """A program that runs in its own session and logs to a file; stopped with SIGTERM, then SIGKILL."""

    def __init__(self, name: str, cmd: list[str], log: Path, cwd: Path | None = None, env: dict | None = None):
        self.name, self.cmd, self.log_path, self.cwd, self.env = name, cmd, log, cwd, env
        self.proc: subprocess.Popen | None = None

    def start(self):
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log = open(self.log_path, "w")
        self.proc = subprocess.Popen(self.cmd, cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL, stdout=self.log,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        return self

    def stop(self):
        if self.proc is None:
            return
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
        self.log.close()

    def output(self) -> str:
        self.log.flush()
        return self.log_path.read_text(errors="replace")


class Daemon(Program):
    """ombred, testnet, offline, on the daemon folder `data`; RPC on a free port of 127.0.0.1."""

    def __init__(self, ombre_bin: Path, data: Path, logs: Path):
        self.rpc_port, p2p = free_port(), free_port()
        self.url = f"127.0.0.1:{self.rpc_port}"
        super().__init__("ombred", [str(ombre_bin / "ombred"), "--testnet", "--offline", "--non-interactive",
                                    "--no-zmq", "--data-dir", str(data.resolve()),
                                    "--rpc-bind-ip", "127.0.0.1", "--rpc-bind-port", str(self.rpc_port),
                                    "--p2p-bind-ip", "127.0.0.1", "--p2p-bind-port", str(p2p),
                                    "--log-level", "0"],
                         logs / f"ombred-{self.rpc_port}.log")

    def rpc(self, method: str, params=None):
        return json_rpc(self.url, method, params)

    def __enter__(self):
        self.start()
        wait_rpc(self.url, "get_info", self.proc)
        return self

    def __exit__(self, *exc):
        self.stop()


def copy_chain(chain: Path, folder: Path) -> Path:
    """A copy of the chain's daemon folder in `folder`, for a daemon that will add blocks to it."""
    target = folder / "daemon"
    shutil.copytree(chain / "daemon", target, ignore=shutil.ignore_patterns("*.log"))
    return target


class Miner(Program):
    """ombre-xmrig with `config` written to <folder>/config.json and its log in <folder>/miner.log. The miner only
    writes its console to a terminal, so the checks read the log file, which holds the same lines."""

    def __init__(self, binary: Path, folder: Path, config: dict, extra: list[str] | None = None):
        folder.mkdir(parents=True, exist_ok=True)
        self.log_file = folder / "miner.log"
        base = {"autosave": False, "background": False, "colors": False, "title": False, "watch": False,
                "dmi": False, "print-time": 5, "health-print-time": 3600, "retries": 5, "retry-pause": 1,
                "log-file": str(self.log_file.resolve()),
                "randomx": {"mode": "light", "1gb-pages": False, "rdmsr": False, "wrmsr": False},
                "cpu": {"enabled": True, "huge-pages": False, "rx": [-1]}}
        base.update(config)
        (folder / "config.json").write_text(json.dumps(base, indent=4))
        env = dict(os.environ, HOME=str(folder.resolve()))         # no ~/.ombre-xmrig.json of the user
        super().__init__("ombre-xmrig", [str(binary.resolve()), "--config", str((folder / "config.json").resolve()),
                                         *(extra or [])],
                         folder / "miner-stdout.log", cwd=folder, env=env)

    def lines(self) -> list[str]:
        try:
            return self.log_file.read_text(errors="replace").splitlines()
        except FileNotFoundError:
            return []

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()


def run_miner(binary: Path, args: list[str], folder: Path, seconds: float = 30) -> tuple[int | None, str]:
    """Runs ombre-xmrig with command line `args` for at most `seconds`; returns (exit code or None when it was still
    running, everything it printed and logged). Its home is `folder`, so no config of the user's is read."""
    folder.mkdir(parents=True, exist_ok=True)
    log = folder / "run.log"
    log.unlink(missing_ok=True)
    env = dict(os.environ, HOME=str(folder.resolve()))
    proc = subprocess.Popen([str(binary.resolve()), *args, "--log-file", str(log.resolve()), "--no-color"],
                            cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=seconds)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGTERM)
        out, _ = proc.communicate()
        code = None
    text = out.decode(errors="replace")
    if log.is_file():
        text += log.read_text(errors="replace")
    return code, text


class StratumPool:
    """A stratum pool on a free port of 127.0.0.1 for one miner at a time. On each login it calls
    `job_for_login(login number, login params)` for the job to answer with; `push(job)` sends a new job.
    It answers every share after checking it with the daemon's calc_pow RPC: the miner's result must be the hash
    that ombred computes for the job's blob with the share's nonce, and it must meet the job's target.
    `logins`, `shares` and `events` record what happened."""

    def __init__(self, daemon: Daemon, job_for_login):
        self.daemon, self.job_for_login = daemon, job_for_login
        self.port = free_port()
        self.url = f"127.0.0.1:{self.port}"
        self.logins: list[dict] = []
        self.shares: list[dict] = []
        self.events: list[str] = []
        self.jobs: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)
        self.writer = None
        pool = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                pool.connection(self)

        socketserver.ThreadingTCPServer.allow_reuse_address = True
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", self.port), Handler)
        self.server.daemon_threads = True

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    def send(self, handler, message: dict):
        handler.wfile.write((json.dumps(message) + "\n").encode())
        handler.wfile.flush()

    def record(self, text: str):
        with self.changed:
            self.events.append(text)
            self.changed.notify_all()

    def connection(self, handler):
        self.record("connected")
        for raw in handler.rfile:
            try:
                message = json.loads(raw)
            except ValueError:
                self.record(f"not JSON: {raw[:80]!r}")
                return
            method, params, mid = message.get("method"), message.get("params") or {}, message.get("id")
            if method == "login":
                with self.changed:
                    self.logins.append(params)
                    number = len(self.logins)
                    self.writer = handler
                    self.changed.notify_all()
                job = self.job_for_login(number, params)
                self.jobs[job["job_id"]] = job
                self.send(handler, {"id": mid, "jsonrpc": "2.0", "error": None,
                                    "result": {"id": f"session{number}", "job": self.public(job),
                                               "extensions": ["algo", "keepalive"], "status": "OK"}})
            elif method == "submit":
                ok, why = self.check(params)
                with self.changed:
                    self.shares.append(dict(params, ok=ok, why=why))
                    self.changed.notify_all()
                self.send(handler, {"id": mid, "jsonrpc": "2.0", "error": None, "result": {"status": "OK"}} if ok
                          else {"id": mid, "jsonrpc": "2.0", "error": {"code": -1, "message": why}})
            elif method == "keepalived":
                self.send(handler, {"id": mid, "jsonrpc": "2.0", "error": None, "result": {"status": "KEEPALIVED"}})
            else:
                self.record(f"method {method}")
        self.record("disconnected")

    @staticmethod
    def public(job: dict) -> dict:
        return {k: v for k, v in job.items() if not k.startswith("_")}

    def push(self, job: dict):
        self.jobs[job["job_id"]] = job
        with self.lock:
            handler = self.writer
        self.send(handler, {"jsonrpc": "2.0", "method": "job", "params": self.public(job)})

    def check(self, params: dict) -> tuple[bool, str]:
        job = self.jobs.get(params.get("job_id"))
        if job is None:
            return False, "Unknown job"
        try:
            nonce = bytes.fromhex(params["nonce"])
            result = bytes.fromhex(params["result"])
        except (KeyError, ValueError):
            return False, "Malformed share"
        if len(nonce) != 4 or len(result) != 32:
            return False, "Malformed share"
        blob = bytearray(bytes.fromhex(job["blob"]))
        major, at = header_fields(blob)
        blob[at:at + 4] = nonce
        pow_hash = bytes.fromhex(self.daemon.rpc("calc_pow", {
            "major_version": major, "height": job["height"], "block_blob": blob.hex(),
            "seed_hash": job["seed_hash"]}))
        if pow_hash != result:
            return False, f"Wrong hash: ombred computes {pow_hash.hex()}"
        if int.from_bytes(result[24:32], "little") >= job["_target"]:
            return False, "Low difficulty share"
        return True, ""

    def wait(self, condition, seconds: float) -> bool:
        """Waits until condition(self) holds; False when `seconds` pass first."""
        end = time.monotonic() + seconds
        with self.changed:
            while not condition(self):
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self.changed.wait(min(left, 1))
        return True


def pool_job(daemon: Daemon, address: str, job_id: str, difficulty: int, algo: str | None) -> dict:
    """A stratum job for the next block of the daemon's chain, paid to `address`, at share `difficulty`.
    `algo` is the job's "algo" field (None leaves it out). Fields starting with _ stay in the pool."""
    t = daemon.rpc("get_block_template", {"wallet_address": address, "reserve_size": 8})
    target = (2**64 - 1) // difficulty
    job = {"blob": t["blockhashing_blob"], "job_id": job_id, "target": target.to_bytes(8, "little").hex(),
           "height": t["height"], "seed_hash": t["seed_hash"], "_target": target}
    if algo is not None:
        job["algo"] = algo
    return job


def build_chain(ombre: Path, ombre_bin: Path, chain: Path = CHAIN, say=print) -> dict:
    """Builds the test chain in `chain` and returns its record, chain.json."""
    record_path = chain / "chain.json"
    if record_path.is_file():
        return json.loads(record_path.read_text())
    shutil.rmtree(chain, ignore_errors=True)                # a run that was stopped half way
    chain.mkdir(parents=True)
    block1 = load_block1(ombre)
    wallets = block1.synthetic_testnet_keys()
    started = time.monotonic()
    with Daemon(ombre_bin, chain / "daemon", chain / "logs") as daemon:
        claims = block1.claims_transaction(block1.synthetic_testnet_manifest(), "testnet")
        say(f"claims transaction {claims['hash'].hex()}, {time.monotonic() - started:.0f} s")
        blob, _ = block1.mine(daemon.url, claims, wallets[0]["address"], int(time.time()) - 3600)
        if daemon.rpc("submit_block", [blob.hex()]).get("status") != "OK":
            raise RuntimeError("the daemon refused block 1")
        header = daemon.rpc("get_block_header_by_height", {"height": 1})["block_header"]
        height = daemon.rpc("get_info")["height"]
    record = {"network": "testnet", "wallets": wallets, "height": height,
              "block1": {"hash": header["hash"], "claims_tx_hash": header["miner_tx_hash"], "claims": 9004,
                         "claims_total": claims["total"]}}
    say(f"block 1 {header['hash']}, claims transaction {header['miner_tx_hash']}, "
        f"{time.monotonic() - started:.0f} s")
    record_path.write_text(json.dumps(record, indent=1))
    return record


def main() -> int:
    p = argparse.ArgumentParser(description="Builds the private Ombre testnet that ombre-xmrig's checks mine on.")
    p.add_argument("--ombre", required=True, help="Ombre's source folder, with its programs in build/release/bin")
    p.add_argument("--ombre-bin", help="Ombre's programs (default <Ombre source>/build/release/bin)")
    p.add_argument("--chain", default=str(CHAIN), help=f"folder for the chain (default {CHAIN})")
    args = p.parse_args()
    ombre = Path(args.ombre).expanduser()
    ombre_bin = Path(args.ombre_bin).expanduser() if args.ombre_bin else ombre / "build" / "release" / "bin"
    if not (ombre / "utils" / "ombre" / "block1.py").is_file() or not (ombre_bin / "ombred").is_file():
        sys.exit(f"{ombre} is not an Ombre source folder with its programs built in {ombre_bin}")
    record = build_chain(ombre, ombre_bin, Path(args.chain), lambda s: print(s, flush=True))
    print(f"CHAIN READY: height {record['height']}, block 1 {record['block1']['hash']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
