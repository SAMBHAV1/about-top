# about:top

A little resource monitor that runs in your browser. It shows CPU, memory, disk, network and a process list, refreshed every ~1.5s. On macOS it also shows compressed memory and memory pressure.

Works on macOS and Linux. You need Python 3.9+, Bash and curl.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
./about-top
```

That opens `http://127.0.0.1:8765`. Other commands:

```sh
./about-top start    # start without opening the browser (e.g. headless)
./about-top status
./about-top stop
```

Set `ABOUT_TOP_PORT` to change the port. Logs go to `about-top-<port>.log`. For debugging, run `.venv/bin/python server.py` in the foreground.

## Notes

- You can filter processes by name, PID or user, sort by any column, or tick **Mine** to see only your own processes.
- **Quit** sends SIGTERM after a confirmation. Shift- or Option-click sends SIGKILL instead. It can only kill what your user account is allowed to kill.
- Nothing is written to disk. The charts keep about 3 minutes of history in memory.
