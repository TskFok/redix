#!/usr/bin/env python3
"""在隔离的临时 Redis 上运行集成测试，不访问用户已配置的实例。"""
import os
from pathlib import Path
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import time


HOST = "127.0.0.1"
PREFERRED_PORT_MIN = 17000
PREFERRED_PORT_MAX = 31999
PREFERRED_PORT_ATTEMPTS = 256
MAX_START_ATTEMPTS = 5
RETRYABLE_BIND_MARKERS = (
    "address already in use",
    "could not create server tcp listening socket",
    "failed listening on port",
    "cannot assign requested address",
)


def reserve_port():
    for _ in range(PREFERRED_PORT_ATTEMPTS):
        candidate = random.randint(PREFERRED_PORT_MIN, PREFERRED_PORT_MAX)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reservation:
            try:
                reservation.bind((HOST, candidate))
                reservation.listen()
                return reservation.getsockname()[1]
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reservation:
        reservation.bind((HOST, 0))
        reservation.listen()
        return reservation.getsockname()[1]


def read_log_tail(log_path, max_lines=20, max_chars=2000):
    try:
        content = Path(log_path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not content:
        return ""
    tail = "\n".join(content.splitlines()[-max_lines:])
    return tail[-max_chars:] if len(tail) > max_chars else tail


def stop_server(server):
    if server.poll() is None:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()


def start_isolated_redis(executable, directory):
    for attempt in range(1, MAX_START_ATTEMPTS + 1):
        port = reserve_port()
        log_path = Path(directory) / f"redis-{attempt}.log"
        with log_path.open("wb") as log:
            server = subprocess.Popen([
                executable, "--bind", HOST, "--port", str(port),
                "--save", "", "--appendonly", "no", "--dir", directory,
            ], stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                exit_code = server.poll()
                if exit_code is not None:
                    log_tail = read_log_tail(log_path)
                    lowered = log_tail.lower()
                    detail = f"临时 Redis 启动失败（端口 {port}，退出码 {exit_code}）。"
                    if log_tail:
                        detail += f"\nRedis 日志：\n{log_tail}"
                    if attempt < MAX_START_ATTEMPTS and any(
                        marker in lowered for marker in RETRYABLE_BIND_MARKERS
                    ):
                        print(
                            f"临时 Redis 端口冲突，准备重试（第 {attempt}/{MAX_START_ATTEMPTS} 次失败）：{detail}",
                            file=sys.stderr,
                            flush=True,
                        )
                        break
                    raise RuntimeError(detail)
                try:
                    with socket.create_connection((HOST, port), timeout=0.5) as client:
                        client.sendall(b"*2\r\n$4\r\nINFO\r\n$6\r\nserver\r\n")
                        with client.makefile("rb") as reply:
                            header = reply.readline()
                            if header.startswith(b"$"):
                                info = reply.read(int(header[1:]))
                                if f"\nprocess_id:{server.pid}\r\n".encode() in info:
                                    return server, port
                except OSError:
                    pass
                time.sleep(0.05)
            else:
                log_tail = read_log_tail(log_path)
                detail = f"等待临时 Redis 超时（端口 {port}）。"
                if log_tail:
                    detail += f"\nRedis 日志：\n{log_tail}"
                raise RuntimeError(detail)
        except BaseException:
            stop_server(server)
            raise
        stop_server(server)
    raise RuntimeError("多次重试后仍无法启动临时 Redis。")


def main():
    executable = shutil.which("redis-server")
    if executable is None:
        print("未找到 redis-server，请先安装后重试。", file=sys.stderr)
        return 1
    root = Path(__file__).resolve().parent.parent
    with tempfile.TemporaryDirectory(prefix="redix-redis-test-") as directory:
        server, port = start_isolated_redis(executable, directory)
        try:
            env = os.environ.copy()
            # Do not inherit addresses that might point to a user's running database.
            for name in list(env):
                if name.startswith("REDIX_TEST_REDIS"):
                    del env[name]
            env["REDIX_TEST_REDIS_URL"] = f"redis://{HOST}:{port}"
            print("运行隔离 Redis 测试；Redis Stack 模块测试仍单独跳过。", flush=True)
            result = subprocess.run([
                "cargo", "test", "--manifest-path", "src-tauri/Cargo.toml",
                "--test", "redis_integration",
                "--test", "collection_integration",
                "--test", "stream_entries_integration",
                "--test", "bulk_tasks_integration",
                "--test", "stream_advanced_integration",
                "--test", "string_value_integration",
                "--", "--ignored", "--nocapture", "--test-threads=1",
            ], cwd=root, env=env).returncode
            if result != 0:
                return result
            return subprocess.run([
                "cargo", "test", "--manifest-path", "src-tauri/Cargo.toml",
                "--test", "analysis_tasks_integration", "standalone_",
                "--", "--ignored", "--nocapture", "--test-threads=1",
            ], cwd=root, env=env, timeout=180).returncode
        finally:
            stop_server(server)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError) as error:
        print(f"本地 Redis 测试未完成：{error}", file=sys.stderr)
        sys.exit(1)
