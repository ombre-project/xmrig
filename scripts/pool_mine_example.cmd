:: Example batch file for mining Ombre at a pool
::
:: Format:
::	ombre-xmrig.exe -o <pool address>:<pool port> -u <pool username/wallet> -p <pool password>
::
:: Fields:
::	pool address		The host name of the pool stratum or its IP address.
::	pool port 		The port of the pool's stratum to connect to. Check your pool's getting started page.
::	pool username/wallet 	For most pools, this is the Ombre address you want to mine to.
::	pool password 		For most pools this can be just 'x'.
::
:: The coin (ombre) and the algorithm (rx/ombre) are the defaults and the only ones this miner knows.
:: A pool job for any other algorithm is refused.

cd /d "%~dp0"
ombre-xmrig.exe -o YOUR_POOL:3333 -u YOUR_OMBRE_ADDRESS -p x
pause
