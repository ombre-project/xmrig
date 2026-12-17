#!/usr/bin/env python3.15
# /// script
# requires-python = ">=3.15"
# dependencies = []
# ///
# Commit 4.3 check. Standard library only; needs Python 3.15 or newer.
# XMRig 6.27.0 mines Monero and about twenty other coins, never Ombre: it has no algorithm with Ombre's RandomX
# Argon2 salt "OmbreRX1", so every hash it computes for an Ombre block is wrong. It also gives 1% of the mining
# time to its developer's pool, and takes any coin or algorithm a config, the command line or a pool names.
# Commit 4.3 makes it ombre-xmrig, which mines only Ombre: one algorithm, rx/ombre, and one coin, ombre;
# no donation code; only RandomX on the CPU built. The check runs build/ombre-xmrig:
#   1. --version and --help name ombre-xmrig and the version in src/version.h;
#   2. the program holds no xmrig.com host name: no donation pool, no benchmark server;
#   3. another coin or algorithm, before or after --url, is refused with a message, and the miner does not start;
#      coin OMB with algo rx/ombre is taken;
#   4. of a config with an Ombre pool and a Monero pool, only the Ombre pool is used;
#   5. donate-level 5 still means no donation: the miner prints DONATE 0%;
#   6. solo mining refuses a Monero address and takes Ombre's mainnet, testnet and stagenet addresses;
#   7. solo mining on a private testnet (ombred, offline, on a copy of the runner's chain): ombred accepts two
#      blocks the miner finds, rejects none, and the blocks pay the miner's address;
#   8. pool mining through a small stratum pool: the miner logs in with the algorithm list ["rx/ombre"], refuses a
#      job for rx/0 and logs in again, then mines a job without "algo" and a job for "rx/ombre"; every share is the
#      hash ombred's calc_pow computes for the job's blob with the share's nonce, and meets the job's target;
#   9. src/config.json mines solo for Ombre on 127.0.0.1:19744, and README.md builds and runs ombre-xmrig.
# Run from ombre-xmrig's source folder (the runner's chain mode builds the chain first):
#   python3.15 tests/ombre/commit-4.3-check.py --ombre <Ombre source folder>
#   (or: uv run --python 3.15 tests/ombre/commit-4.3-check.py --ombre <Ombre source folder>)
import sys
if sys.version_info < (3, 15):
    sys.exit(f"This script needs Python 3.15 or newer; this is Python {sys.version.split()[0]}.")
import argparse, concurrent.futures, json, os, re, subprocess, tempfile, time
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))
import ombre_testnet as testnet

if not os.path.isfile("src/donate.h") or not os.path.isfile("tests/ombre/run-tests.py"):
    sys.exit("src/donate.h not found: run this from ombre-xmrig's source folder")
p = argparse.ArgumentParser()
p.add_argument("--ombre", required=True)
p.add_argument("--ombre-bin")
p.add_argument("--chain", default=str(testnet.CHAIN))
p.add_argument("--miner", default=str(testnet.MINER))
args = p.parse_args()
OMBRE = Path(args.ombre).expanduser()
OMBRE_BIN = Path(args.ombre_bin).expanduser() if args.ombre_bin else OMBRE / "build" / "release" / "bin"
CHAIN, MINER = Path(args.chain), Path(args.miner)
MONERO_MAINNET_PREFIX = 18                          # Monero's CRYPTONOTE_PUBLIC_ADDRESS_BASE58_PREFIX
OMBRE_PREFIXES = {"mainnet": 7, "testnet": 85, "stagenet": 109}    # Ombre's, from its src/cryptonote_config.h
SOLO_BLOCKS = 2                                     # blocks 2 and 3 have difficulty 1,000 on testnet
SHARE_DIFFICULTY = 100
results = []

def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + (f"   [{detail}]" if detail != "" else ""), flush=True)
    results.append(bool(ok))

def version_h() -> tuple[str, str]:
    text = Path("src/version.h").read_text()
    name = re.search(r'#define APP_NAME\s+"([^"]+)"', text).group(1)
    version = re.search(r'#define APP_VERSION\s+"([^"]+)"', text).group(1)
    return name, version

def refused(text: str, key: str, value: str) -> bool:
    return (f'is not used: "{key}": "{value}" is not Ombre' in text
            and "no valid configuration found" in text)

def tx_public_key(extra: list[int]) -> bytes | None:
    """The transaction public key in a transaction's extra field (tag 1)."""
    data, i = bytes(extra), 0
    while i < len(data):
        tag = data[i]
        if tag == 1:
            return data[i + 1:i + 33]
        if tag == 0:                                # padding: the rest
            return None
        if tag == 2:                                # nonce: a length byte, then the bytes
            i += 2 + data[i + 1]
            continue
        return None
    return None

def pays(block1, block: dict, wallet: dict) -> bool:
    """Whether the miner transaction of `block` (get_block's JSON) pays `wallet`: the one-time key of its output 0
    is Hs(8 a R || 0) G + B, with a the wallet's view secret, B its spend public key, R the transaction key."""
    miner_tx = json.loads(block["json"])["miner_tx"]
    target = miner_tx["vout"][0]["target"]
    key = bytes.fromhex(target["tagged_key"]["key"] if "tagged_key" in target else target.get("key", ""))
    r = tx_public_key(miner_tx["extra"])
    if r is None or len(key) != 32:
        return False
    view = int.from_bytes(bytes.fromhex(wallet["view_secret"]), "little")
    spend = int.from_bytes(bytes.fromhex(wallet["spend_secret"]), "little")
    derivation = block1.pt_encode(block1.pt_mul(8 * view, block1.pt_decode(r)))
    s = block1.hash_to_scalar(derivation + block1.varint(0))
    expected = block1.pt_encode(block1.pt_add(block1.mul_g(s), block1.pt_decode(block1.public_key(spend))))
    return expected == key

def solo(daemon: testnet.Daemon, folder: Path, wallet: dict) -> tuple[list[str], int, float]:
    """Mines with the miner in daemon mode until ombred holds SOLO_BLOCKS more blocks (at most 5 minutes).
    Returns the miner's log, the height reached and the seconds it took."""
    start_height = daemon.rpc("get_info")["height"]
    config = {"randomx": {"mode": "light", "1gb-pages": False, "rdmsr": False, "wrmsr": False},
              "cpu": {"enabled": True, "huge-pages": False, "rx": [-1, -1]},
              "pools": [{"url": daemon.url, "user": wallet["address"], "daemon": True,
                         "daemon-poll-interval": 1000}]}
    began = time.monotonic()
    with testnet.Miner(MINER, folder, config) as miner:
        height = start_height
        while time.monotonic() - began < 300 and height < start_height + SOLO_BLOCKS:
            time.sleep(1)
            height = daemon.rpc("get_info")["height"]
            if miner.proc.poll() is not None:
                break
        took = time.monotonic() - began
        time.sleep(2)                               # the miner logs the answer to its last submit
        lines = miner.lines()
    return lines, height, took

def pool_mining(daemon: testnet.Daemon, folder: Path, wallet: dict) -> tuple[testnet.StratumPool, list[str], dict]:
    """Mines through a stratum pool: login 1 gets a job for rx/0, login 2 a job without "algo"; after two shares of
    that job the pool sends a job for "rx/ombre" and waits for two shares of it (at most 4 minutes in all)."""
    jobs = {}

    def job_for_login(number: int, params: dict) -> dict:
        if number == 1:
            jobs["monero"] = testnet.pool_job(daemon, wallet["address"], "monero-1", SHARE_DIFFICULTY, "rx/0")
            return jobs["monero"]
        jobs["no-algo"] = testnet.pool_job(daemon, wallet["address"], f"no-algo-{number}", SHARE_DIFFICULTY, None)
        return jobs["no-algo"]

    def good(pool: testnet.StratumPool, job_id: str) -> int:
        return sum(1 for s in pool.shares if s["job_id"] == job_id and s["ok"])

    config = {"randomx": {"mode": "light", "1gb-pages": False, "rdmsr": False, "wrmsr": False},
              "cpu": {"enabled": True, "huge-pages": False, "rx": [-1]}}
    with testnet.StratumPool(daemon, job_for_login) as pool:
        config["pools"] = [{"url": pool.url, "user": wallet["address"], "pass": "x", "keepalive": True}]
        with testnet.Miner(MINER, folder, config) as miner:
            pool.wait(lambda q: "no-algo" in jobs and good(q, jobs["no-algo"]["job_id"]) >= 2, 150)
            if "no-algo" in jobs:
                jobs["ombre"] = testnet.pool_job(daemon, wallet["address"], "ombre-3", SHARE_DIFFICULTY, "rx/ombre")
                pool.push(jobs["ombre"])
                pool.wait(lambda q: good(q, "ombre-3") >= 2, 90)
            time.sleep(1)
            lines = miner.lines()
    return pool, lines, jobs

try:
    name, version = version_h()
    if not MINER.is_file():
        raise SystemExit(f"{MINER} not found: build ombre-xmrig first (README.md)")
    with tempfile.TemporaryDirectory(prefix="ombre-xmrig-4.3-") as tmp:
        tmp = Path(tmp)
        # 1. names
        shown = subprocess.run([str(MINER.resolve()), "--version"], capture_output=True, text=True, timeout=60,
                               env=dict(os.environ, HOME=str(tmp))).stdout
        helped = subprocess.run([str(MINER.resolve()), "--help"], capture_output=True, text=True, timeout=60,
                                env=dict(os.environ, HOME=str(tmp))).stdout
        check(f"--version and --help name {name} {version}", name == "ombre-xmrig"
              and shown.startswith(f"{name} {version}\n") and helped.startswith(f"Usage: {name} [OPTIONS]")
              and "only rx/ombre" in helped and "no developer donation" in helped, shown.splitlines()[:1])
        # 2. hosts
        hosts = sorted(set(re.findall(rb"[A-Za-z0-9.-]*xmrig\.com", MINER.read_bytes())))
        check("the program holds no xmrig.com host name (donation pools, benchmark server)", not hosts,
              ", ".join(h.decode() for h in hosts))
        # 3. other coins and algorithms
        cases = [(["-o", "127.0.0.1:1", "--coin", "monero"], "coin", "monero"),
                 (["--coin", "XMR", "-o", "127.0.0.1:1"], "coin", "XMR"),
                 (["-o", "127.0.0.1:1", "-a", "rx/0"], "algo", "rx/0"),
                 (["-a", "cn/r", "-o", "127.0.0.1:1"], "algo", "cn/r")]
        wrong = []
        for n, (cmd, key, value) in enumerate(cases):
            code, text = testnet.run_miner(MINER, cmd, tmp / f"refuse-{n}", 30)
            if code != 2 or not refused(text, key, value):
                wrong.append(f"{' '.join(cmd)}: exit {code}")
        code, text = testnet.run_miner(MINER, ["-o", "127.0.0.1:1", "-a", "rx/ombre", "--coin", "OMB"],
                                       tmp / "ombre-names", 4)
        taken = code is None and "POOL #1      127.0.0.1:1 coin Ombre" in text and "is not used" not in text
        check("another coin or algorithm is refused, before or after --url; coin OMB with algo rx/ombre is taken",
              not wrong and taken, "; ".join(wrong) or f"OMB/rx/ombre taken: {taken}")
        # 4. and 5. a config with two pools and a donation level
        two = tmp / "two-pools.json"
        two.write_text(json.dumps({"donate-level": 5, "pools": [
            {"url": "127.0.0.1:1", "coin": "ombre", "user": "x"},
            {"url": "127.0.0.1:2", "coin": "monero", "user": "x"}]}))
        code, text = testnet.run_miner(MINER, ["--config", str(two), "--donate-level", "5"], tmp / "two-pools", 5)
        check("of a config with an Ombre pool and a Monero pool, only the Ombre pool is used", code is None
              and "POOL #1      127.0.0.1:1 coin Ombre" in text and "POOL #2" not in text
              and 'pool 127.0.0.1:2 is not used: "coin": "monero" is not Ombre' in text,
              f"exit {code}; lines with POOL: {[l.strip() for l in text.splitlines() if 'POOL #' in l]}")
        donate = re.search(r"DONATE\s+(\d+)%", text)
        check("donate-level 5 in the config and on the command line still means no donation: DONATE 0%",
              donate is not None and donate.group(1) == "0", donate.group(0) if donate else "no DONATE line")

        if not (CHAIN / "chain.json").is_file():
            raise SystemExit(f"The test chain is not in {CHAIN}: run tests/ombre/run-tests.py ... chain first.")
        record = json.loads((CHAIN / "chain.json").read_text())
        block1 = testnet.load_block1(OMBRE)
        wallets = record["wallets"]
        # 6. addresses: the same keys as a Monero address and as Ombre's three networks' addresses
        spend = int.from_bytes(bytes.fromhex(wallets[0]["spend_secret"]), "little")
        view = int.from_bytes(bytes.fromhex(wallets[0]["view_secret"]), "little")
        keys = (block1.public_key(spend), block1.public_key(view))
        addresses = {"monero": block1.address(MONERO_MAINNET_PREFIX, *keys)}
        addresses |= {net: block1.address(prefix, *keys) for net, prefix in OMBRE_PREFIXES.items()}
        if addresses["testnet"] != wallets[0]["address"]:
            raise RuntimeError("the testnet address made here is not test wallet 1's")
        with concurrent.futures.ThreadPoolExecutor(len(addresses)) as runs:
            texts = dict(zip(addresses, runs.map(
                lambda net: testnet.run_miner(MINER, ["-o", "127.0.0.1:1", "-u", addresses[net], "--daemon"],
                                              tmp / f"address-{net}", 4)[1], addresses)))
        said = {net: "refused" if 'connect error: "Invalid wallet address."' in text
                else "taken" if "connect error" in text else "?" for net, text in texts.items()}
        check("solo mining refuses a Monero address and takes Ombre's mainnet, testnet and stagenet addresses",
              said == {"monero": "refused", "mainnet": "taken", "testnet": "taken", "stagenet": "taken"}, said)

        # 7. solo mining
        with testnet.Daemon(OMBRE_BIN, testnet.copy_chain(CHAIN, tmp / "solo"), tmp / "logs") as daemon:
            start = daemon.rpc("get_info")["height"]
            lines, height, took = solo(daemon, tmp / "solo-miner", wallets[0])
            accepted = [l for l in lines if " accepted (" in l]
            rejected = [l for l in lines if " rejected (" in l or " error" in l]
            blocks = [daemon.rpc("get_block", {"height": h}) for h in range(start, height)]
            paid = [pays(block1, b, wallets[0]) for b in blocks]
            jobs = [l for l in lines if "new job from" in l and "algo rx/ombre" in l]
        check(f"solo mining: ombred accepts {SOLO_BLOCKS} blocks the miner finds, rejects none, and the blocks pay "
              "the miner's address", height - start >= SOLO_BLOCKS and len(accepted) >= SOLO_BLOCKS
              and not rejected and paid and all(paid) and jobs,
              f"height {start} -> {height} in {took:.0f} s; accepted {len(accepted)}, rejected {len(rejected)}; "
              f"pay the address: {paid}; {rejected[:1]}")

        # 8. pool mining
        with testnet.Daemon(OMBRE_BIN, testnet.copy_chain(CHAIN, tmp / "pool"), tmp / "logs") as daemon:
            pool, lines, jobs = pool_mining(daemon, tmp / "pool-miner", wallets[1])
        logins = pool.logins
        algos = [l.get("algo") for l in logins]
        agent_ok = all(str(l.get("agent", "")).startswith(f"{name}/{version} ") for l in logins)
        monero_shares = [s for s in pool.shares if s["job_id"] == "monero-1"]
        refused_job = any('unsupported algorithm "rx/0" detected' in l for l in lines)
        bad = [f"{s['job_id']}: {s['why']}" for s in pool.shares if not s["ok"]]
        counts = {j: sum(1 for s in pool.shares if s["job_id"] == jobs[j]["job_id"] and s["ok"])
                  for j in ("no-algo", "ombre") if j in jobs}
        check("pool mining: logs in with [\"rx/ombre\"], refuses a job for rx/0 and logs in again, mines a job "
              "without algo and one for rx/ombre; every share is ombred's hash and meets the target",
              len(logins) >= 2 and all(a == ["rx/ombre"] for a in algos) and agent_ok and refused_job
              and not monero_shares and counts.get("no-algo", 0) >= 2 and counts.get("ombre", 0) >= 2 and not bad,
              f"logins {len(logins)}, algo lists {algos[:2]}, agent ok {agent_ok}, rx/0 refused {refused_job}, "
              f"rx/0 shares {len(monero_shares)}, good shares {counts}, bad {bad[:2]}")

    # 9. files
    config = json.loads(Path("src/config.json").read_text())
    pool = config["pools"][0]
    readme = Path("README.md").read_text()
    check("src/config.json mines solo for Ombre on 127.0.0.1:19744, and README.md builds and runs ombre-xmrig",
          pool.get("coin") == "ombre" and pool.get("algo") == "rx/ombre" and pool.get("url") == "127.0.0.1:19744"
          and pool.get("daemon") is True and config.get("donate-level") == 0 and "opencl" not in config
          and "cuda" not in config and "libuv1-dev libssl-dev libhwloc-dev" in readme
          and "./ombre-xmrig -o 127.0.0.1:19744 -u YOUR_OMBRE_ADDRESS --daemon" in readme,
          f"pool {pool.get('url')}, coin {pool.get('coin')}, algo {pool.get('algo')}")
except SystemExit:
    raise
except Exception as e:
    check("check completed", False, f"{type(e).__name__}: {e}")

passed = sum(results)
if passed != len(results):
    print(f"\n{len(results) - passed} of {len(results)} checks FAILED.")
    sys.exit(1)
print(f"\nALL {passed} CHECKS PASSED")
