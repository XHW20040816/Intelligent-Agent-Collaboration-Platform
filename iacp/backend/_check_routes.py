import ast, os, re, sys
from pathlib import Path

sys.path.insert(0, os.getcwd())
os.environ.setdefault("HF_HUB_OFFLINE", "1")
from app.main import app

routes = set()
for r in app.routes:
    p = getattr(r, "path", None)
    if p:
        routes.add(p)
norm = lambda p: re.sub(r"\{[^}]+\}", "{}", p)
rs = {norm(p) for p in routes}
print("route count:", len(rs))
pat = re.compile(r"^/api/")
hits = {}
for f in list(Path("tests").rglob("*.py")) + list(Path("tests_ops").rglob("*.py")):
    src = f.read_text(encoding="utf-8-sig")
    try:
        tree = ast.parse(src)
    except SyntaxError:
        continue
    for n in ast.walk(tree):
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and pat.match(n.value) and " " not in n.value and "\n" not in n.value:
            v = n.value.split("?")[0]
            v2 = norm(re.sub(r"\{[^}]*\}", "{}", v))
            if v2 in rs:
                continue
            if re.search(r"%s|f\"", v):
                continue
            hits.setdefault(str(f), set()).add(n.value)
print("--- unmatched path literals ---")
for f, vals in sorted(hits.items()):
    print(f)
    for v in sorted(vals):
        print("   ", v)
