import importlib.util
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).with_name("test-local-cluster.py")
SPEC = importlib.util.spec_from_file_location("test_local_cluster", SCRIPT)
cluster = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cluster)


class FakeSocket:
    next_ephemeral_port = 51000

    def __init__(self, *_args, fail_non_zero=False, **_kwargs):
        self.closed = False
        self.port = None
        self.fail_non_zero = fail_non_zero

    def setsockopt(self, *_args):
        pass

    def bind(self, address):
        self.assert_open()
        host, port = address
        assert host == "127.0.0.1"
        if port == 0:
            self.port = FakeSocket.next_ephemeral_port
            FakeSocket.next_ephemeral_port += 1
        else:
            if self.fail_non_zero:
                raise OSError("Address already in use")
            assert cluster.PREFERRED_PORT_MIN <= port <= cluster.PREFERRED_PORT_MAX
            self.port = port

    def listen(self):
        self.assert_open()

    def getsockname(self):
        self.assert_open()
        return "127.0.0.1", self.port

    def close(self):
        self.closed = True

    def assert_open(self):
        if self.closed:
            raise AssertionError("socket reservation was released too early")


class FakeChild:
    def __init__(self, running=True, wait_times_out=False, returncode=0, pid=1234):
        self.running = running
        self.wait_times_out = wait_times_out
        self.returncode = returncode
        self.pid = pid
        self.terminated = 0
        self.killed = 0
        self.waited = 0

    def poll(self):
        return None if self.running else self.returncode

    def terminate(self):
        self.terminated += 1

    def wait(self, timeout=None):
        self.waited += 1
        if self.wait_times_out and timeout is not None and self.killed == 0:
            raise cluster.subprocess.TimeoutExpired("redis-server", timeout)
        self.running = False

    def kill(self):
        self.killed += 1


class ClusterLauncherSafetyTests(unittest.TestCase):
    def test_child_environment_drops_all_inherited_redis_test_addresses(self):
        inherited = {
            "PATH": os.environ.get("PATH", ""),
            "REDIX_TEST_REDIS_URL": "redis://user-instance:6379",
            "REDIX_TEST_REDIS_STACK_URL": "redis://user-stack:6379",
            "REDIX_TEST_REDIS_CLUSTER_URLS": "redis://user-cluster:7000",
        }

        result = cluster.test_environment(
            inherited,
            ["redis://127.0.0.1:17000", "redis://127.0.0.1:17002"],
        )

        self.assertEqual(result["PATH"], inherited["PATH"])
        self.assertEqual(
            result["REDIX_TEST_REDIS_CLUSTER_URLS"],
            "redis://127.0.0.1:17000,redis://127.0.0.1:17002",
        )
        self.assertNotIn("REDIX_TEST_REDIS_URL", result)
        self.assertNotIn("REDIX_TEST_REDIS_STACK_URL", result)

    def test_six_unique_ports_remain_reserved_until_context_exit(self):
        reservations = []

        def create_socket(*_args, **_kwargs):
            reservation = FakeSocket()
            reservations.append(reservation)
            return reservation

        with mock.patch.object(socket, "socket", side_effect=create_socket):
            with cluster.reserve_ports(6) as ports:
                self.assertEqual(len(ports), 6)
                self.assertEqual(len(set(ports)), 6)
                self.assertTrue(
                    all(
                        cluster.PREFERRED_PORT_MIN <= port <= cluster.PREFERRED_PORT_MAX
                        for port in ports
                    )
                )
                self.assertTrue(all(not reservation.closed for reservation in reservations))
            self.assertTrue(all(reservation.closed for reservation in reservations))

    def test_reserve_ports_falls_back_to_ephemeral_when_preferred_range_is_busy(self):
        created = []

        def create_socket(*_args, **_kwargs):
            reservation = FakeSocket(fail_non_zero=True)
            created.append(reservation)
            return reservation

        with mock.patch.object(cluster, "PREFERRED_PORT_ATTEMPTS", 4):
            with mock.patch.object(socket, "socket", side_effect=create_socket):
                with cluster.reserve_ports(2) as ports:
                    self.assertEqual(len(ports), 2)
                    self.assertEqual(len(set(ports)), 2)
                    active = [item for item in created if not item.closed]
                    self.assertEqual(len(active), 2)
                self.assertTrue(all(item.closed for item in created))

    def test_node_config_binds_only_loopback_and_uses_separate_bus_port(self):
        config = cluster.node_config(Path('node "one"'), 17000, 17001)

        self.assertIn("bind 127.0.0.1", config)
        self.assertIn("protected-mode yes", config)
        self.assertIn("port 17000", config)
        self.assertIn("cluster-port 17001", config)
        self.assertIn("cluster-enabled yes", config)
        self.assertNotIn("cluster-bus-port-protected-mode", config)
        self.assertIn("cluster-config-file nodes.conf", config)
        self.assertIn("appendonly no", config)
        self.assertIn('save ""', config)
        self.assertIn('dir "node \\"one\\""', config)

    def test_node_config_can_disable_cluster_bus_protected_mode_while_keeping_loopback(self):
        config = cluster.node_config(
            Path("node-one"),
            17000,
            17001,
            disable_cluster_bus_protected_mode=True,
        )

        self.assertIn("bind 127.0.0.1", config)
        self.assertIn("protected-mode yes", config)
        self.assertIn("cluster-bus-port-protected-mode no", config)

    def test_cleanup_terminates_only_the_children_it_is_given(self):
        stopped = FakeChild(running=True)
        killed = FakeChild(running=True, wait_times_out=True)
        already_exited = FakeChild(running=False)
        unrelated = FakeChild(running=True)

        cluster.stop_children([stopped, killed, already_exited])

        self.assertEqual((stopped.terminated, stopped.killed), (1, 0))
        self.assertEqual((killed.terminated, killed.killed), (1, 1))
        self.assertEqual((already_exited.terminated, already_exited.killed), (0, 0))
        self.assertEqual((unrelated.terminated, unrelated.killed), (0, 0))

    def test_pid_verification_rejects_a_listener_not_owned_by_its_child(self):
        child = FakeChild(running=True, pid=4242)
        with mock.patch.object(cluster, "read_process_id", return_value=9999):
            with self.assertRaisesRegex(RuntimeError, "PID"):
                cluster.wait_for_owned_servers([(17000, child)], timeout=0.01)

    def test_wait_for_owned_servers_reports_exit_code_and_redis_log_on_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            log_path = Path(temporary) / "redis.log"
            log_path.write_text(
                "Could not create server TCP listening socket 127.0.0.1:17001: bind: Address already in use\n",
                encoding="utf-8",
            )
            child = FakeChild(running=False, returncode=1, pid=71864)
            with self.assertRaises(cluster.NodeStartupError) as caught:
                cluster.wait_for_owned_servers([(17000, child, log_path)], timeout=0.01)

        self.assertTrue(caught.exception.retryable)
        self.assertFalse(caught.exception.needs_disable_cluster_bus_protected_mode)
        self.assertIn("71864", str(caught.exception))
        self.assertIn("退出码 1", str(caught.exception))
        self.assertIn("Address already in use", str(caught.exception))

    def test_wait_for_owned_servers_detects_cluster_bus_protected_mode_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            log_path = Path(temporary) / "redis.log"
            log_path.write_text(
                "*** FATAL CONFIG FILE ERROR (Redis 8.12.0) ***\n"
                "cluster-bus-port-protected-mode is enabled but tls-cluster is disabled, "
                "Either set 'tls-cluster yes', or set 'cluster-bus-port-protected-mode no'\n",
                encoding="utf-8",
            )
            child = FakeChild(running=False, returncode=1, pid=75015)
            with self.assertRaises(cluster.NodeStartupError) as caught:
                cluster.wait_for_owned_servers([(26683, child, log_path)], timeout=0.01)

        self.assertFalse(caught.exception.retryable)
        self.assertTrue(caught.exception.needs_disable_cluster_bus_protected_mode)

    def test_bad_directive_for_cluster_bus_protected_mode_is_not_treated_as_override_needed(self):
        log_text = (
            "*** FATAL CONFIG FILE ERROR (Redis 7.4.2) ***\n"
            ">>> 'cluster-bus-port-protected-mode no'\n"
            "Bad directive or wrong number of arguments\n"
        )
        self.assertFalse(cluster.requires_cluster_bus_protected_mode_override(log_text))

    def test_start_cluster_nodes_releases_ports_per_node(self):
        reservations = []
        observed_open_counts = []

        def create_socket(*_args, **_kwargs):
            reservation = FakeSocket()
            reservations.append(reservation)
            return reservation

        def fake_popen(_cmd, **_kwargs):
            observed_open_counts.append(sum(not item.closed for item in reservations))
            return FakeChild(running=True, pid=5000 + len(observed_open_counts))

        with tempfile.TemporaryDirectory() as temporary:
            children = []
            with (
                mock.patch.object(socket, "socket", side_effect=create_socket),
                mock.patch.object(cluster.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(
                    cluster,
                    "wait_for_owned_servers",
                    side_effect=lambda *_args, **_kwargs: None,
                ),
            ):
                nodes = cluster.start_cluster_nodes("redis-server", Path(temporary), children)

        self.assertEqual(len(nodes), 3)
        self.assertEqual(len(children), 3)
        self.assertEqual(observed_open_counts, [4, 2, 0])
        self.assertTrue(all(item.closed for item in reservations))

    def test_start_cluster_nodes_retries_on_port_bind_conflict_and_cleans_failed_children(self):
        spawned_children = []
        wait_calls = 0

        def fake_popen(_cmd, **_kwargs):
            child = FakeChild(running=True, pid=6000 + len(spawned_children))
            spawned_children.append(child)
            return child

        def fake_wait(entries, **_kwargs):
            nonlocal wait_calls
            wait_calls += 1
            if wait_calls == 2:
                raise cluster.NodeStartupError(
                    "bind: Address already in use",
                    retryable=True,
                )

        with tempfile.TemporaryDirectory() as temporary:
            children = []
            with (
                mock.patch.object(socket, "socket", side_effect=lambda *_a, **_kw: FakeSocket()),
                mock.patch.object(cluster.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(cluster, "wait_for_owned_servers", side_effect=fake_wait),
            ):
                nodes = cluster.start_cluster_nodes(
                    "redis-server", Path(temporary), children, max_attempts=3
                )

        self.assertEqual(len(nodes), 3)
        self.assertEqual(len(children), 3)
        self.assertEqual(len(spawned_children), 5)
        self.assertEqual(spawned_children[0].terminated, 1)
        self.assertEqual(spawned_children[1].terminated, 1)
        self.assertEqual(spawned_children[2].terminated, 0)

    def test_start_cluster_nodes_does_not_retry_non_bind_errors(self):
        spawn_count = 0

        def fake_popen(_cmd, **_kwargs):
            nonlocal spawn_count
            spawn_count += 1
            return FakeChild(running=True, pid=7000 + spawn_count)

        with tempfile.TemporaryDirectory() as temporary:
            children = []
            with (
                mock.patch.object(socket, "socket", side_effect=lambda *_a, **_kw: FakeSocket()),
                mock.patch.object(cluster.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(
                    cluster,
                    "wait_for_owned_servers",
                    side_effect=cluster.NodeStartupError("fatal config error", retryable=False),
                ),
            ):
                with self.assertRaisesRegex(cluster.NodeStartupError, "fatal config error"):
                    cluster.start_cluster_nodes(
                        "redis-server", Path(temporary), children, max_attempts=3
                    )

        self.assertEqual(spawn_count, 1)
        self.assertEqual(children, [])

    def test_start_cluster_nodes_retries_once_with_cluster_bus_protected_mode_disabled(self):
        seen_configs = []

        def fake_popen(cmd, **_kwargs):
            config_text = Path(cmd[1]).read_text(encoding="utf-8")
            seen_configs.append(config_text)
            return FakeChild(running=True, pid=8000 + len(seen_configs))

        def fake_wait(_entries, **_kwargs):
            if "cluster-bus-port-protected-mode no" not in seen_configs[-1]:
                raise cluster.NodeStartupError(
                    "cluster-bus-port-protected-mode is enabled",
                    retryable=False,
                    needs_disable_cluster_bus_protected_mode=True,
                )

        with tempfile.TemporaryDirectory() as temporary:
            children = []
            with (
                mock.patch.object(socket, "socket", side_effect=lambda *_a, **_kw: FakeSocket()),
                mock.patch.object(cluster.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(cluster, "wait_for_owned_servers", side_effect=fake_wait),
            ):
                nodes = cluster.start_cluster_nodes(
                    "redis-server", Path(temporary), children, max_attempts=1
                )

        self.assertEqual(len(nodes), 3)
        self.assertEqual(len(children), 3)
        self.assertEqual(len(seen_configs), 4)
        self.assertNotIn("cluster-bus-port-protected-mode no", seen_configs[0])
        self.assertTrue(
            all("cluster-bus-port-protected-mode no" in config for config in seen_configs[1:])
        )

    def test_start_cluster_nodes_does_not_loop_if_cluster_bus_override_still_fails(self):
        spawn_count = 0

        def fake_popen(_cmd, **_kwargs):
            nonlocal spawn_count
            spawn_count += 1
            return FakeChild(running=True, pid=9000 + spawn_count)

        with tempfile.TemporaryDirectory() as temporary:
            children = []
            with (
                mock.patch.object(socket, "socket", side_effect=lambda *_a, **_kw: FakeSocket()),
                mock.patch.object(cluster.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(
                    cluster,
                    "wait_for_owned_servers",
                    side_effect=cluster.NodeStartupError(
                        "cluster-bus-port-protected-mode is enabled",
                        retryable=False,
                        needs_disable_cluster_bus_protected_mode=True,
                    ),
                ),
            ):
                with self.assertRaisesRegex(
                    cluster.NodeStartupError, "cluster-bus-port-protected-mode"
                ):
                    cluster.start_cluster_nodes(
                        "redis-server", Path(temporary), children, max_attempts=3
                    )

        self.assertEqual(spawn_count, 2)
        self.assertEqual(children, [])

    def test_owned_children_are_stopped_on_failure_timeout_and_interrupt(self):
        for error in (
            RuntimeError("failed"),
            cluster.subprocess.TimeoutExpired("cargo test", 180),
            KeyboardInterrupt(),
        ):
            child = FakeChild(running=True)
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(cluster, "stop_children") as stop:
                    with self.assertRaises(type(error)):
                        with cluster.owned_children() as children:
                            children.append(child)
                            raise error
                    stop.assert_called_once_with([child])


if __name__ == "__main__":
    unittest.main()
