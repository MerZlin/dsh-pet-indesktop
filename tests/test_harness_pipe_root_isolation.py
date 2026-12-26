# -*- coding: utf-8 -*-
"""并行 Harness 命名管道按 (profile, store 根) 派生与进程内不复用错连接。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from pet.harness_client import HarnessSupervisor, pipe_name_for
from pet.harness_client.errors import HarnessConnectError
from pet.harness_client.instance_facts import ConnectionExpectation, InstanceFacts
from pet.harness_client.transport import canonical_store_root


def _expect(profile_id, root):
    return ConnectionExpectation(profile_id=profile_id, store_root=str(root))


def _fake_client(profile_id, root):
    facts = InstanceFacts(
        profile_id=profile_id, store_root=str(root), workspace_root=str(root),
        workspace_id="", backend_id="backend:local-harness", connection_id=None,
        server_pid=1, server_started_at="")
    return SimpleNamespace(
        connection_usable=True,
        hello=SimpleNamespace(instance_facts=facts),
        expect=_expect(profile_id, root),
        close=lambda: None,
    )


def test_supervisor_probe_uses_the_lease_store_root(tmp_path, monkeypatch):
    from pet.harness_client import supervisor as supervisor_mod

    seen = []

    class _Probe:
        def __init__(self, profile_id, *, store_root=None, connect_timeout=None):
            seen.append((profile_id, store_root))

        def start(self):
            raise HarnessConnectError("no endpoint")

    monkeypatch.setattr(supervisor_mod, "NamedPipeTransport", _Probe)
    supervisor = HarnessSupervisor(tmp_path / "state")
    try:
        root = tmp_path / "store"
        assert supervisor._lease_named_pipe(
            "profile:probe", root=root, script=None, approval="ask",
            workspace=None, client_kind="pet-assistant", env=None) is None
    finally:
        supervisor.close()
    assert seen == [("profile:probe", root)]


def test_same_profile_on_a_different_root_is_not_reused(tmp_path):
    profile = "profile:shared-root"
    root_a = tmp_path / "root-a"
    root_b = tmp_path / "root-b"
    root_a.mkdir()
    root_b.mkdir()
    supervisor = HarnessSupervisor(tmp_path / "state")
    try:
        client_a = _fake_client(profile, root_a)
        supervisor._register(profile, client_a, announce=False, root=root_a)
        assert supervisor._shared_lease(
            profile, _expect(profile, root_b), root=root_b) is None
        lease = supervisor._shared_lease(
            profile, _expect(profile, root_a), root=root_a)
        assert lease is not None and lease.client is client_a
        lease.close()
        assert supervisor.status()["profiles"][profile]["leases"] == 1
    finally:
        supervisor.close()


def test_supervisor_status_aggregates_same_profile_across_roots(tmp_path):
    profile = "profile:status-root"
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    supervisor = HarnessSupervisor(tmp_path / "state")
    try:
        supervisor._register(
            profile, _fake_client(profile, root_a), announce=False, root=root_a)
        supervisor._register(
            profile, _fake_client(profile, root_b), announce=False, root=root_b)
        entry = supervisor.status()["profiles"][profile]
        assert entry["leases"] == 2
        assert entry["sharedClient"] is True
    finally:
        supervisor.close()


class _FakeProcess:
    def __init__(self, pid):
        self.pid = pid
        self.stopped = False

    def alive(self):
        return not self.stopped

    def stop(self, timeout=5.0):
        self.stopped = True


def _owned_instance(supervisor, profile, root, pid):
    client = _fake_client(profile, root)
    supervisor._register(profile, client, announce=False, root=root)
    key = supervisor._instance_key(profile, root)
    supervisor._owned[key] = _FakeProcess(pid)
    supervisor._write_state(
        profile,
        {"pid": pid, "pipeName": pipe_name_for(profile, root), "root": str(root)},
        root=root,
    )
    return key


def test_supervisor_lock_and_state_paths_are_isolated_per_root(tmp_path):
    profile = "profile:paths"
    root_a = tmp_path / "root-a"
    root_b = tmp_path / "root-b"
    root_a.mkdir()
    root_b.mkdir()
    supervisor = HarnessSupervisor(tmp_path / "state")
    try:
        lock_a = supervisor.lock_path(profile, root_a)
        lock_b = supervisor.lock_path(profile, root_b)
        state_a = supervisor.state_path(profile, root_a)
        state_b = supervisor.state_path(profile, root_b)
        assert lock_a != lock_b
        assert state_a != state_b
        assert supervisor.lock_path(profile, str(root_a).replace("\\", "/")) == lock_a
        assert supervisor.state_path(profile, str(root_a) + "/") == state_a
        supervisor._write_state(profile, {"pid": 11}, root=root_a)
        supervisor._write_state(profile, {"pid": 22}, root=root_b)
        assert supervisor.read_state(profile, root_a)["pid"] == 11
        assert supervisor.read_state(profile, root_b)["pid"] == 22
        aggregated = supervisor.read_state(profile)
        assert {item["pid"] for item in aggregated["instances"]} == {11, 22}
        state_b.unlink()
        assert supervisor.read_state(profile)["pid"] == 11
        state_a.unlink()
        assert supervisor.read_state(profile) == {}
    finally:
        supervisor.close()


def test_stopping_one_root_keeps_the_other_root_and_its_state(tmp_path):
    profile = "profile:stop-one"
    root_a = tmp_path / "root-a"
    root_b = tmp_path / "root-b"
    root_a.mkdir()
    root_b.mkdir()
    supervisor = HarnessSupervisor(tmp_path / "state")
    try:
        key_a = _owned_instance(supervisor, profile, root_a, 101)
        key_b = _owned_instance(supervisor, profile, root_b, 202)
        process_a = supervisor._owned[key_a]
        process_b = supervisor._owned[key_b]
        with pytest.raises(ValueError, match="multiple store roots"):
            supervisor.stop_profile(profile)
        assert process_a.stopped is False and process_b.stopped is False
        assert supervisor.state_path(profile, root_a).is_file()
        assert supervisor.state_path(profile, root_b).is_file()

        assert supervisor.stop_profile(profile, root=root_a) is True
        assert process_a.stopped is True and process_b.stopped is False
        assert not supervisor.state_path(profile, root_a).exists()
        assert supervisor.state_path(profile, root_b).is_file()
        assert supervisor.read_state(profile, root_b)["pid"] == 202
        assert key_b in supervisor._clients and key_b in supervisor._leases

        assert supervisor.stop_profile(profile) is True
        assert process_b.stopped is True
        assert not supervisor.state_path(profile, root_b).exists()
    finally:
        supervisor.close()


def test_supervisor_status_lists_each_root_and_never_fakes_a_unique_pid(tmp_path):
    profile = "profile:status-instances"
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    supervisor = HarnessSupervisor(tmp_path / "state")
    try:
        _owned_instance(supervisor, profile, root_a, 111)
        _owned_instance(supervisor, profile, root_b, 222)
        entry = supervisor.status()["profiles"][profile]
        assert entry["leases"] == 2
        assert entry["sharedClient"] is True
        assert entry["ownedPid"] is None
        instances = {item["root"]: item for item in entry["instances"]}
        assert set(instances) == {
            canonical_store_root(root_a), canonical_store_root(root_b)}
        assert instances[canonical_store_root(root_a)]["ownedPid"] == 111
        assert instances[canonical_store_root(root_b)]["ownedPid"] == 222
        assert instances[canonical_store_root(root_a)]["leases"] == 1
    finally:
        supervisor.close()


def test_shared_lease_reads_the_pid_of_its_own_root(tmp_path):
    profile = "profile:lease-pid"
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    supervisor = HarnessSupervisor(tmp_path / "state")
    try:
        client_a = _fake_client(profile, root_a)
        client_b = _fake_client(profile, root_b)
        supervisor._register(profile, client_a, announce=False, root=root_a)
        supervisor._register(profile, client_b, announce=False, root=root_b)
        supervisor._write_state(profile, {"pid": 111}, root=root_a)
        supervisor._write_state(profile, {"pid": 222}, root=root_b)
        lease_a = supervisor._shared_lease(profile, _expect(profile, root_a), root=root_a)
        lease_b = supervisor._shared_lease(profile, _expect(profile, root_b), root=root_b)
        assert lease_a is not None and lease_a.client is client_a
        assert lease_b is not None and lease_b.client is client_b
        assert lease_a.pid == 111
        assert lease_b.pid == 222
        lease_a.close()
        lease_b.close()
        assert supervisor.read_state(profile, root_a)["pid"] == 111
        assert supervisor.read_state(profile, root_b)["pid"] == 222
    finally:
        supervisor.close()


def test_diagnose_passes_the_given_root_to_the_transport(tmp_path, monkeypatch):
    from pet.harness_client import diagnose

    seen = {}

    class _Transport:
        def __init__(self, profile_id, *, store_root=None, connect_timeout=1.0):
            seen["profile_id"] = profile_id
            seen["store_root"] = store_root

        def start(self):
            raise HarnessConnectError("no endpoint")

    monkeypatch.setattr(diagnose, "NamedPipeTransport", _Transport)
    root = tmp_path / "store"
    report = diagnose.describe_endpoint("profile:diag", store_root=root)
    assert report["occupied"] is False
    assert seen == {"profile_id": "profile:diag", "store_root": root}
