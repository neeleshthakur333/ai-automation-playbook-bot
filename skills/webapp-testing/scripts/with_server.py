#!/usr/bin/env python3
"""
Start one or more servers, wait for them to be ready, run a command, then clean up.

Usage:
    # Single server
    python scripts/with_server.py --server "npm run dev" --port 5173 -- python automation.py
    python scripts/with_server.py --server "npm start" --port 3000 -- python test.py

    # Multiple servers
    python scripts/with_server.py \
      --server "cd backend && python server.py" --port 3000 \
      --server "cd frontend && npm run dev" --port 5173 \
      -- python test.py
"""

import subprocess
import socket
import time
import sys
import argparse
import threading
import os
import signal

def is_server_ready(port, timeout=30):
    """Wait for server to be ready by polling the port."""
    start_time = time.time()
    while time.time() - start_time < timeout:
        try:
            with socket.create_connection(('localhost', port), timeout=1):
                return True
        except (socket.error, ConnectionRefusedError):
            time.sleep(0.5)
    return False


def group_alive(pgid):
    """Return True while any non-zombie process remains in the process group."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    # Orphaned children may remain as zombies if the init process does not reap them.
    if os.path.isdir("/proc"):
        alive = False
        inspected = False
        try:
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                try:
                    with open(f"/proc/{entry}/stat", "r") as fh:
                        stat = fh.read()
                    fields = stat[stat.rfind(")") + 2:].split()
                    state, group = fields[0], int(fields[2])
                    inspected = True
                    if group == pgid and state not in ("Z", "X"):
                        alive = True
                        break
                except (OSError, ValueError, IndexError):
                    continue
        except OSError:
            return True
        if inspected:
            return alive
    return True


def stop_server(process, timeout=5):
    """Stop the shell and every server process it started in its session."""
    try:
        if os.name != "posix":
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            return

        pgid = process.pid  # start_new_session=True makes the child the group leader

        def send(sig):
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                pass

        def wait_for_group(limit):
            deadline = time.monotonic() + limit
            while True:
                process.poll()  # Reap the shell so it does not keep the group alive.
                if not group_alive(pgid):
                    return True
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)

        send(signal.SIGTERM)
        if not wait_for_group(timeout):
            send(signal.SIGKILL)
            wait_for_group(timeout)
        process.wait()
    finally:
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


class Terminated(SystemExit):
    def __init__(self, signum):
        super().__init__(128 + signum)
        self.signum = signum


def handle_sigterm(signum, frame):
    # Convert termination into a normal exit so the finally block cleans up.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise Terminated(signum)


def run_command(command):
    with subprocess.Popen(command) as process:
        try:
            return process.wait()
        except Terminated as exc:
            # Give the command a chance to close its browser and other resources.
            if process.poll() is None:
                process.send_signal(exc.signum)
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            raise
        except BaseException:
            process.kill()
            process.wait()
            raise


def main():
    parser = argparse.ArgumentParser(description='Run command with one or more servers')
    parser.add_argument('--server', action='append', dest='servers', required=True, help='Server command (can be repeated)')
    parser.add_argument('--port', action='append', dest='ports', type=int, required=True, help='Port for each server (must match --server count)')
    parser.add_argument('--timeout', type=int, default=30, help='Timeout in seconds per server (default: 30)')
    parser.add_argument('command', nargs=argparse.REMAINDER, help='Command to run after server(s) ready')

    args = parser.parse_args()

    # Remove the '--' separator if present
    if args.command and args.command[0] == '--':
        args.command = args.command[1:]

    if not args.command:
        print("Error: No command specified to run")
        sys.exit(1)

    # Parse server configurations
    if len(args.servers) != len(args.ports):
        print("Error: Number of --server and --port arguments must match")
        sys.exit(1)

    servers = []
    for cmd, port in zip(args.servers, args.ports):
        servers.append({'cmd': cmd, 'port': port})

    server_processes = []

    try:
        # Start all servers
        for i, server in enumerate(servers):
            print(f"Starting server {i+1}/{len(servers)}: {server['cmd']}")

            # Use shell=True to support commands with cd and &&
            process = subprocess.Popen(
                server['cmd'],
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=(os.name == "posix")
            )
            server_processes.append(process)

            # Wait for this server to be ready
            print(f"Waiting for server on port {server['port']}...")
            if not is_server_ready(server['port'], timeout=args.timeout):
                raise RuntimeError(f"Server failed to start on port {server['port']} within {args.timeout}s")

            print(f"Server ready on port {server['port']}")

        print(f"\nAll {len(servers)} server(s) ready")

        # Run the command
        print(f"Running: {' '.join(args.command)}\n")
        sys.exit(run_command(args.command))

    finally:
        # Do not let a termination signal interrupt cleanup halfway through.
        previous = None
        if os.name == "posix" and threading.current_thread() is threading.main_thread():
            if signal.getsignal(signal.SIGTERM) is handle_sigterm:
                previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        # Clean up all servers
        print(f"\nStopping {len(server_processes)} server(s)...")
        for i, process in enumerate(server_processes):
            stop_server(process)
            print(f"Server {i+1} stopped")
        print("All servers stopped")
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


if __name__ == '__main__':
    if os.name == "posix":
        signal.signal(signal.SIGTERM, handle_sigterm)
    main()