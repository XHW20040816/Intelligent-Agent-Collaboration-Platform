from app.schemas.task import DAGEdge, DAGNode, TaskDAG


def build_dag(subtasks: list[dict], project: dict | None = None) -> TaskDAG:
    nodes = []
    edges = []
    for st in subtasks:
        try:
            priority = int(st.get("priority", 3))
        except (TypeError, ValueError):
            priority = 3
        node = DAGNode(
            node_id=str(st["node_id"]),
            agent_type=st["agent_type"],
            description=st["description"],
            input_hint=st.get("input_hint", ""),
            dependencies=[str(d) for d in st.get("dependencies", [])],
            files=[str(f) for f in st.get("files", []) if isinstance(f, str)],
            priority=max(1, min(5, priority)),
            acceptance=[str(a) for a in st.get("acceptance", []) if isinstance(a, str)],
        )
        nodes.append(node)
        for dep in node.dependencies:
            edges.append(DAGEdge(source=dep, target=node.node_id, data_type="output"))
    return TaskDAG(nodes=nodes, edges=edges, project=project or {})


def validate_dag(dag: TaskDAG) -> bool:
    node_ids = {n.node_id for n in dag.nodes}
    for node in dag.nodes:
        for dep in node.dependencies:
            if dep not in node_ids:
                return False
    return not _has_cycle(dag)


def _has_cycle(dag: TaskDAG) -> bool:
    adj: dict[str, list[str]] = {n.node_id: n.dependencies for n in dag.nodes}
    visited: set[str] = set()
    stack: set[str] = set()

    def dfs(node_id: str) -> bool:
        visited.add(node_id)
        stack.add(node_id)
        for dep in adj.get(node_id, []):
            if dep not in visited:
                if dfs(dep):
                    return True
            elif dep in stack:
                return True
        stack.discard(node_id)
        return False

    for node in dag.nodes:
        if node.node_id not in visited:
            if dfs(node.node_id):
                return True
    return False


def topological_levels(nodes: list[DAGNode]) -> list[list[str]]:
    in_degree = {n.node_id: len(n.dependencies) for n in nodes}
    adj_map: dict[str, list[str]] = {n.node_id: [] for n in nodes}
    for n in nodes:
        for dep in n.dependencies:
            adj_map[dep].append(n.node_id)

    levels: list[list[str]] = []
    remaining = dict(in_degree)
    while remaining:
        level = [nid for nid, deg in remaining.items() if deg == 0]
        if not level:
            raise ValueError("DAG contains a cycle")
        levels.append(level)
        for nid in level:
            del remaining[nid]
            for nb in adj_map.get(nid, []):
                if nb in remaining:
                    remaining[nb] -= 1
    return levels
