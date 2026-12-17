# ombre-xmrig

ombre-xmrig is [XMRig](https://github.com/xmrig/xmrig) 6.27.0, the RandomX CPU miner, changed to mine Ombre and nothing else.

## What differs from XMRig

- **One algorithm, `rx/ombre`:** RandomX v1, Monero's `rx/0`, with Ombre's Argon2 salt `OmbreRX1`, as in `external/randomx/src/configuration.h` of Ombre's source.
  Coin `ombre` (or `OMB`) and algorithm `rx/ombre` are the defaults and the only values the miner knows.
- **Every other coin or algorithm is refused.** A pool in the config or on the command line that names another coin or algorithm is not used, and the miner says so. A pool job for another algorithm is refused, and the miner reconnects. In solo mining, an address that is not an Ombre address (mainnet, testnet or stagenet) is refused.
- **No developer donation.** The donation code is not built, so the miner connects only to the pools and daemons in its own config. `--donate-level` and `donate-level` are accepted and ignored.
- **CPU only.** The GPU backends (OpenCL, CUDA), the builtin benchmark (it hashes `rx/0` and submits to xmrig.com) and the algorithm families other than RandomX are not built, whatever `-D` options CMake gets.
- The program is `ombre-xmrig`. Besides the file given with `--config`, it reads `config.json` beside the program, `~/.ombre-xmrig.json` or `~/.config/ombre-xmrig.json`, the first one that has a usable pool.

## Build on Debian or Ubuntu

```
sudo apt install build-essential cmake libuv1-dev libssl-dev libhwloc-dev
mkdir build
cd build
cmake ..
make -j$(nproc)
```

On two cores the build takes about a minute and needs less than 500 MB of memory. The result is `build/ombre-xmrig`.
One build serves every x86-64 CPU: the RandomX JIT compiler and the code that fills the dataset choose AES, AVX2 and the other instructions when the miner starts, so a generic build mines as fast as one made for the machine.

## Solo mining with your own node

The node must be synced, and the miner needs its RPC port without `--restricted-rpc`, because `get_block_template` and `submit_block` are not open in restricted mode. On the same machine as the node:

```
./ombre-xmrig -o 127.0.0.1:19744 -u YOUR_OMBRE_ADDRESS --daemon
```

The RPC ports are 19744 on mainnet, 29744 on testnet and 39744 on stagenet. The mined blocks pay `YOUR_OMBRE_ADDRESS`.
Block 1 is the claims block, made with `utils/ombre/block1.py` of Ombre's source; the miner mines from block 2 on, so start it once the node holds block 1.
`src/config.json` is the same setup as a config file: copy it beside the program, put your address in `user`, and start `./ombre-xmrig`.

## Pool mining

```
./ombre-xmrig -o POOL:PORT -u YOUR_OMBRE_ADDRESS -p x
```

The miner logs in with the algorithm list `["rx/ombre"]`. A job without an `algo` field is mined as `rx/ombre`.

## Speed

RandomX runs fastest in fast mode (2 GB of memory for the dataset, the default when there is room) with huge pages.
`scripts/enable_1gb_pages.sh` and `scripts/randomx_boost.sh` (MSR changes for some CPUs) set them up and need root rights; without them the miner works, more slowly.
The miner prints its speed every minute; `h` prints it at once.

## Tests

`tests/ombre/` checks this fork against a private Ombre testnet, built with the programs and `utils/ombre/block1.py` of an Ombre source folder. Python 3.15 or newer, standard library only:

```
python3.15 tests/ombre/run-tests.py selftest
python3.15 tests/ombre/run-tests.py --ombre ~/ombre chain
python3.15 tests/ombre/run-tests.py --ombre ~/ombre checks
```

(or `uv run --python 3.15 tests/ombre/run-tests.py ...`). `--ombre` names an Ombre source folder with its programs built in `build/release/bin`.
The chain mode makes block 1, the testnet claims block, once in `build/testnet-chain` (about a minute). The checks mine on copies of it, in solo mode and through a small stratum pool that checks every share with the node's `calc_pow` RPC (about 2 minutes, at most 700 MB of memory).

## License and credits

GPL-3.0, as XMRig; see `LICENSE`. XMRig is written by its developers at https://github.com/xmrig/xmrig, and the RandomX code comes from tevador's RandomX with XMRig's changes.
XMRig's author asks those who mine without the donation to consider a one-off donation, to the XMR address in `src/donate.h`.
