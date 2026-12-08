
import os
import pty
import tty
import select
import threading
import time

PORT = "/tmp/amputrain"

master, slave = pty.openpty()
tty.setraw(slave)

slave_path = os.ttyname(slave)

if os.path.lexists(PORT):
    os.unlink(PORT)

os.symlink(slave_path, PORT)

print(f"PTY ready: {PORT} -> {slave_path}")
print("Start game with:")
print(f"  python3 game.py --emg {slave_path}")
print()
print("Commands: 1=E1, 2=E2, b=BOTH, 0=NEUTRAL, q=QUIT")


def read_game():
    """Read messages sent by the game toward the PTY master."""
    while True:
        try:
            ready, _, _ = select.select([master], [], [], 0.2)
            if ready:
                data = os.read(master, 1024)
                if data:
                    print(f"\nGAME → {data.decode(errors='replace').strip()}")
        except OSError:
            break


threading.Thread(target=read_game, daemon=True).start()


def send_state(e1, e2):
    message = f"EMG_STATE,{e1},{80 if e1 else 0},{e2},{80 if e2 else 0}\n"
    os.write(master, message.encode())


try:
    while True:
        cmd = input("Send> ").strip().lower()

        if cmd == "q":
            break

        states = {
            "1": (1, 0),
            "2": (0, 1),
            "b": (1, 1),
            "0": (0, 0),
        }

        if cmd not in states:
            print("Invalid command")
            continue

        e1, e2 = states[cmd]

        # Send for 500 ms at approximately 20 Hz.
        for _ in range(10):
            send_state(e1, e2)
            time.sleep(0.05)

        # Release both channels so the next action can trigger.
        for _ in range(5):
            send_state(0, 0)
            time.sleep(0.05)

        print("Sent:", cmd)

finally:
    os.close(master)
    os.close(slave)
    if os.path.islink(PORT):
        os.unlink(PORT)
