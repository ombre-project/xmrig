:: Example batch file for mining Ombre solo
::
:: Format:
::	ombre-xmrig.exe -o <node address>:<node port> -u <wallet address> --daemon
::
:: Fields:
::	node address		The host name or IP address of your own ombred node.
::	node port 		The RPC port of your ombred node: 19744 on mainnet, 29744 on testnet, 39744 on stagenet.
::	wallet address		Your Ombre address, from ombre-wallet-cli or ombre-wallet-rpc.
::
:: The coin (ombre) and the algorithm (rx/ombre) are the defaults and the only ones this miner knows.

cd /d "%~dp0"
ombre-xmrig.exe -o YOUR_NODE_IP:19744 -u YOUR_OMBRE_ADDRESS --daemon
pause
