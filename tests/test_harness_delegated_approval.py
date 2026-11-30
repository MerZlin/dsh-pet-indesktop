from pet.harness_client.projection import approval_from_notification


def test_delegated_approval_keeps_child_identity_but_has_parent_route():
    wire = dict(profileId="profile:test", instanceId="instance:test", instanceEpoch=1,
                backendId="backend:test", sessionId="session:child", branchId="branch:child",
                turnId="turn:child", operationId="operation:child")
    parent = dict(wire, sessionId="session:parent", branchId="branch:parent", turnId="turn:parent")
    request = approval_from_notification(dict(identity=wire, requestId="request:child",
        operationId="operation:child", delegation=dict(parentIdentity=parent, taskId="task:child", expiresAt="2099-01-01T00:00:00Z")))
    assert request.identity.turn_id == "turn:child"
    assert request.route_identity.turn_id == "turn:parent"
