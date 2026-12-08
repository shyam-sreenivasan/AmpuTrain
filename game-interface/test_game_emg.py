
import os
import pty
import tty
import time

master, slave = pty.openpty()
tty.setraw(slave)

path = "/tmp/amputrain"

if os.path.lexists(path):
    os.unlink(path)

os.symlink(os.ttyname(slave), path)
print(f"Game EMG port: {path} -> {os.ttyname(slave)}")
print("Commands: 1 = E1, 2 = E2, b = BOTH, 0 = neutral, q = quit")

try:
    while True:
        cmd = input("Send> ").strip().lower()

        states = {
            "1": "EMG_STATE,1,80,0,0\n",
            "2": "EMG_STATE,0,0,1,80\n",
            "b": "EMG_STATE,1,80,1,80\n",
            "0": "EMG_STATE,0,0,0,0\n",
        }

        if cmd == "q":
            break

        if cmd not in states:
            print("Unknown command")
            continue

        # Hold the state long enough for the game to detect it.
        for _ in range(10):
            os.write(master, states[cmd].encode())
            time.sleep(0.05)

        # Release to neutral so the next contraction can be detected.
        for _ in range(4):
            os.write(master, b"EMG_STATE,0,0,0,0\n")
            time.sleep(0.05)

        print("Sent:", cmd)

finally:
    os.close(master)
    os.close(slave)
    if os.path.islink(path):
        os.unlink(path)
