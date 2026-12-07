#!/usr/bin/env python3
"""在三个隔离的 loopback Redis 子进程上运行 Cluster 集成测试。"""

from contextlib import contextmanager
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
# 避开 Linux (32768..60999) 与 macOS/Windows (49152..65535) 的临时出站端口区间，
# 同时也低于 Redis Cluster 默认 +10000 端口偏移上限 55535。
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


class NodeStartupError(RuntimeError):
    def __init__(
        self,
        message,
        *,
        retryable=False,
        needs_disable_cluster_bus_protected_mode=False,
    ):
        super().__init__(message)
        self.retryable = retryable
        self.needs_disable_cluster_bus_protected_mode = (
            needs_disable_cluster_bus_protected_mode
        )


def _bind_reserved_socket(port):
    reservation = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        reservation.bind((HOST, port))
        reservation.listen()
        return reservation
    except OSError:
        reservation.close()
        raise


def _reserve_single_socket(used_ports):
    for _ in range(PREFERRED_PORT_ATTEMPTS):
        candidate = random.randint(PREFERRED_PORT_MIN, PREFERRED_PORT_MAX)
        if candidate in used_ports:
            continue
        try:
            reservation = _bind_reserved_socket(candidate)
        except OSError:
            continue
        actual_port = reservation.getsockname()[1]
        if actual_port in used_ports:
            reservation.close()
            continue
        used_ports.add(actual_port)
        return reservation

    reservation = _bind_reserved_socket(0)
    actual_port = reservation.getsockname()[1]
    used_ports.add(actual_port)
    return reservation


@contextmanager
def reserve_port_sockets(count):
    reservations = []
    used_ports = set()
    try:
        for _ in range(count):
            reservations.append(_reserve_single_socket(used_ports))
        yield reservations
    finally:
        for reservation in reservations:
            reservation.close()


@contextmanager
def reserve_ports(count):
    with reserve_port_sockets(count) as reservations:
        yield [reservation.getsockname()[1] for reservation in reservations]


def node_config(
    directory,
    client_port,
    bus_port,
    *,
    disable_cluster_bus_protected_mode=False,
):
    escaped_directory = str(directory).replace("\\", "\\\\").replace('"', '\\"')
    lines = [
        f"bind {HOST}",
        "protected-mode yes",
        f"port {client_port}",
        f"cluster-port {bus_port}",
        "cluster-enabled yes",
    ]
    if disable_cluster_bus_protected_mode:
        lines.append("cluster-bus-port-protected-mode no")
    lines.extend(
        [
            "cluster-config-file nodes.conf",
            "cluster-node-timeout 5000",
            f"cluster-announce-ip {HOST}",
            f"cluster-announce-port {client_port}",
            f"cluster-announce-bus-port {bus_port}",
            'save ""',
            "appendonly no",
            "daemonize no",
            f'dir "{escaped_directory}"',
            "",
        ]
    )
    return "\n".join(lines)


def test_environment(inherited, seed_urls):
    environment = {
        name: value
        for name, value in inherited.items()
        if not name.startswith("REDIX_TEST_REDIS")
    }
    environment["REDIX_TEST_REDIS_CLUSTER_URLS"] = ",".join(seed_urls)
    return environment


def read_log_tail(log_path, max_lines=20, max_chars=2000):
    if log_path is None:
        return ""
    try:
        content = Path(log_path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not content:
        return ""
    lines = content.splitlines()[-max_lines:]
    tail = "\n".join(lines)
    if len(tail) > max_chars:
        tail = tail[-max_chars:]
    return tail


def is_retryable_bind_failure(log_text):
    lowered = log_text.lower()
    return any(marker in lowered for marker in RETRYABLE_BIND_MARKERS)


def requires_cluster_bus_protected_mode_override(log_text):
    lowered = log_text.lower()
    return "cluster-bus-port-protected-mode" in lowered and (
        "cluster-bus-port-protected-mode is enabled" in lowered
        or "tls-cluster" in lowered
    )


def read_process_id(port, timeout=0.5):
    with socket.create_connection((HOST, port), timeout=timeout) as client:
        client.sendall(b"*2\r\n$4\r\nINFO\r\n$6\r\nserver\r\n")
        with client.makefile("rb") as reply:
            header = reply.readline()
            if not header:
                raise EOFError("INFO server 连接提前关闭。")
            if not header.startswith(b"$"):
                raise RuntimeError("INFO server 未返回 bulk string。")
            size = int(header[1:].strip())
            if size < 0 or size > 4 * 1024 * 1024:
                raise RuntimeError("INFO server 响应长度无效。")
            info = reply.read(size).decode("utf-8", errors="strict")
    for line in info.splitlines():
        if line.startswith("process_id:"):
            return int(line.split(":", 1)[1])
    raise RuntimeError("INFO server 缺少 process_id。")


def wait_for_owned_servers(nodes, timeout=15):
    pending = {}
    for entry in nodes:
        if len(entry) == 2:
            port, child = entry
            log_path = None
        else:
            port, child, log_path = entry
        pending[port] = (child, log_path)

    deadline = time.monotonic() + timeout
    while pending and time.monotonic() < deadline:
        for port, (child, log_path) in list(pending.items()):
            exit_code = child.poll()
            if exit_code is not None:
                log_tail = read_log_tail(log_path)
                detail = f"临时 Redis 子进程 {child.pid}（端口 {port}）启动失败，退出码 {exit_code}。"
                if log_tail:
                    detail += f"\nRedis 日志：\n{log_tail}"
                raise NodeStartupError(
                    detail,
                    retryable=is_retryable_bind_failure(log_tail),
                    needs_disable_cluster_bus_protected_mode=requires_cluster_bus_protected_mode_override(
                        log_tail
                    ),
                )
            try:
                actual_pid = read_process_id(port)
            except (OSError, EOFError, UnicodeError, ValueError):
                continue
            if actual_pid != child.pid:
                raise RuntimeError(
                    f"端口 {port} 的 Redis PID {actual_pid} 不属于子进程 {child.pid}。"
                )
            del pending[port]
        if pending:
            time.sleep(0.05)
    if pending:
        details = []
        for port, (_child, log_path) in pending.items():
            log_tail = read_log_tail(log_path)
            if log_tail:
                details.append(f"端口 {port} 日志：\n{log_tail}")
            else:
                details.append(f"端口 {port} 无日志输出")
        raise RuntimeError("等待临时 Redis Cluster 节点超时。\n" + "\n".join(details))


def stop_children(children):
    for child in children:
        if child.poll() is None:
            child.terminate()
    for child in children:
        if child.poll() is None:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


@contextmanager
def owned_children():
    children = []
    try:
        yield children
    finally:
        stop_children(children)


def start_cluster_nodes(redis_server, temporary_root, children, max_attempts=MAX_START_ATTEMPTS):
    attempt = 1
    run_index = 0
    disable_cluster_bus_protected_mode = False
    while attempt <= max_attempts:
        run_index += 1
        attempt_root = temporary_root / f"attempt-{run_index}"
        attempt_root.mkdir()
        try:
            with reserve_port_sockets(6) as reservations:
                nodes = []
                for index in range(3):
                    directory = attempt_root / f"node-{index + 1}"
                    directory.mkdir()
                    client_reservation = reservations[index * 2]
                    bus_reservation = reservations[index * 2 + 1]
                    client_port = client_reservation.getsockname()[1]
                    bus_port = bus_reservation.getsockname()[1]
                    config = directory / "redis.conf"
                    log_path = directory / "redis.log"
                    config.write_text(
                        node_config(
                            directory,
                            client_port,
                            bus_port,
                            disable_cluster_bus_protected_mode=disable_cluster_bus_protected_mode,
                        ),
                        encoding="utf-8",
                    )
                    nodes.append(
                        (
                            directory,
                            config,
                            client_port,
                            bus_port,
                            log_path,
                            client_reservation,
                            bus_reservation,
                        )
                    )

                started_nodes = []
                for (
                    directory,
                    config,
                    client_port,
                    bus_port,
                    log_path,
                    client_reservation,
                    bus_reservation,
                ) in nodes:
                    # 仅在启动当前节点前释放其对应端口，避免并发启动与探测抢占后续节点端口。
                    client_reservation.close()
                    bus_reservation.close()
                    with log_path.open("wb") as log:
                        child = subprocess.Popen(
                            [redis_server, str(config)],
                            stdout=log,
                            stderr=subprocess.STDOUT,
                        )
                    children.append(child)
                    wait_for_owned_servers([(client_port, child, log_path)])
                    started_nodes.append((directory, config, client_port, log_path))

                return started_nodes
        except NodeStartupError as error:
            stop_children(children)
            children.clear()
            if (
                error.needs_disable_cluster_bus_protected_mode
                and not disable_cluster_bus_protected_mode
            ):
                disable_cluster_bus_protected_mode = True
                print(
                    "检测到 Redis 启用了 cluster-bus-port-protected-mode，仅为本地 loopback 隔离测试显式关闭后重试。",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            if not error.retryable or attempt >= max_attempts:
                raise
            print(
                f"临时 Redis 节点端口冲突，准备重试（第 {attempt}/{max_attempts} 次失败）：{error}",
                file=sys.stderr,
                flush=True,
            )
            attempt += 1


def main():
    redis_server = shutil.which("redis-server")
    redis_cli = shutil.which("redis-cli")
    if redis_server is None or redis_cli is None:
        print("未找到 redis-server 或 redis-cli，请先安装后重试。", file=sys.stderr)
        return 1

    root = Path(__file__).resolve().parent.parent
    with tempfile.TemporaryDirectory(prefix="redix-cluster-test-") as temporary:
        with owned_children() as children:
            temporary_root = Path(temporary)
            nodes = start_cluster_nodes(redis_server, temporary_root, children)
            addresses = [f"{HOST}:{node[2]}" for node in nodes]
            cluster = subprocess.run(
                [
                    redis_cli,
                    "--cluster",
                    "create",
                    *addresses,
                    "--cluster-replicas",
                    "0",
                    "--cluster-yes",
                ],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if cluster.returncode != 0:
                raise RuntimeError(
                    "创建临时 Redis Cluster 失败："
                    + (cluster.stderr.strip() or cluster.stdout.strip())
                )

            # Cluster creation must not have replaced any listener with an unrelated process.
            wait_for_owned_servers(
                [(node[2], child, node[3]) for node, child in zip(nodes, children)]
            )
            seed_urls = [f"redis://{address}" for address in addresses]
            environment = test_environment(os.environ, seed_urls)
            print("运行隔离 Redis Cluster 测试（3 primary，随机 client/bus 端口）。", flush=True)
            return subprocess.run(
                [
                    "cargo",
                    "test",
                    "--manifest-path",
                    "src-tauri/Cargo.toml",
                    "--test",
                    "cluster_integration",
                    "--test",
                    "analysis_tasks_integration",
                    "cluster_",
                    "--",
                    "--ignored",
                    "--nocapture",
                    "--test-threads=1",
                ],
                cwd=root,
                env=environment,
                timeout=180,
            ).returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("本地 Redis Cluster 测试已中断。", file=sys.stderr)
        sys.exit(130)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"本地 Redis Cluster 测试未完成：{error}", file=sys.stderr)
        sys.exit(1)
