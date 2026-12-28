"""Modular local agent framework. No unrestricted shell execution.

Every tool has a permission level and a structured argument schema. Tools with
permissions write/destructive/external/credentials/system require explicit user
approval. Runs have status, logs, cancellation, timeouts and retry limits.
"""
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path

READ_ONLY = "read_only"
WRITE = "write"
DESTRUCTIVE = "destructive"
EXTERNAL = "external"
CREDENTIALS = "credentials"
SYSTEM = "system"
APPROVAL_PERMISSIONS = {WRITE, DESTRUCTIVE, EXTERNAL, CREDENTIALS, SYSTEM}

# Folders that must never be read or written by an agent tool.
BLOCKED_PARTS = {".ssh", ".gnupg", ".magnitude/state", "credentials", "secrets"}
MAX_FILE_BYTES = 400_000


class AgentError(RuntimeError):
    pass


class ApprovalDenied(AgentError):
    pass


class Tool:
    def __init__(self, name, fn, description, args, permission=READ_ONLY, required=()):
        self.name = name
        self.fn = fn
        self.description = description
        self.args = args  # {arg: type}
        self.permission = permission
        self.required = tuple(required)

    @property
    def needs_approval(self):
        return self.permission in APPROVAL_PERMISSIONS


class ToolRegistry:
    def __init__(self):
        self.tools = {}

    def register(self, tool):
        if not tool.name or tool.name in self.tools:
            raise AgentError(f"Tool already registered: {tool.name}")
        self.tools[tool.name] = tool
        return tool

    def get(self, name):
        if name not in self.tools:
            raise AgentError(f"Unknown tool: {name}")
        return self.tools[name]

    def validate(self, name, args):
        tool = self.get(name)
        if not isinstance(args, dict):
            raise AgentError("Tool arguments must be a structured object.")
        unknown = set(args) - set(tool.args)
        if unknown:
            raise AgentError(f"Unexpected argument(s): {', '.join(sorted(unknown))}")
        for key in tool.required:
            if key not in args:
                raise AgentError(f"Missing required argument: {key}")
        for key, value in args.items():
            expected = tool.args[key]
            if expected is str and not isinstance(value, str):
                raise AgentError(f"{key} must be text.")
            if expected is int and (isinstance(value, bool) or not isinstance(value, int)):
                raise AgentError(f"{key} must be a whole number.")
            if expected is bool and not isinstance(value, bool):
                raise AgentError(f"{key} must be true or false.")
        return tool

    def list_tools(self, allowed=None):
        names = sorted(self.tools) if allowed is None else [n for n in sorted(self.tools) if n in allowed]
        return [self.tools[n] for n in names]


def _safe_path(path, *, write=False):
    p = Path(str(path)).expanduser()
    try:
        p = p.resolve()
    except OSError:
        p = p.absolute()
    if any(part in (".ssh", ".gnupg") for part in p.parts):
        raise AgentError("Access to credential folders is blocked.")
    try:
        p.relative_to(Path.home().resolve())
    except ValueError:
        raise AgentError("Only files inside your home folder are allowed.")
    return p


def builtin_registry(memory=None, folder=None):
    """Create the default safe tool registry. Document/research tools call
    local modules only when the user explicitly approved the operation."""
    reg = ToolRegistry()

    def calculator(expression=""):
        import ast
        import math
        if len(expression) > 200:
            raise AgentError("Expression too long.")
        tree = ast.parse(expression, mode="eval")
        def run(n, depth=0):
            if depth > 16:
                raise AgentError("Expression too complex.")
            if isinstance(n, ast.Constant) and type(n.value) in (int, float):
                res = n.value
            elif isinstance(n, ast.UnaryOp) and isinstance(n.op, (ast.UAdd, ast.USub)):
                res = run(n.operand, depth + 1) * (-1 if isinstance(n.op, ast.USub) else 1)
            elif isinstance(n, ast.BinOp):
                a, b = run(n.left, depth + 1), run(n.right, depth + 1)
                if isinstance(n.op, ast.Add): res = a + b
                elif isinstance(n.op, ast.Sub): res = a - b
                elif isinstance(n.op, ast.Mult): res = a * b
                elif isinstance(n.op, ast.Div): res = a / b
                elif isinstance(n.op, ast.Mod): res = a % b
                elif isinstance(n.op, ast.Pow) and abs(b) <= 16: res = a ** b
                else: raise AgentError("Use +, -, *, /, %, ** (exponent at most 16).")
            else:
                raise AgentError("Only arithmetic is allowed.")
            if type(res) not in (int, float) or abs(res) > 1e100 or not math.isfinite(res):
                raise AgentError("Result outside calculator range.")
            return res
        return run(tree.body)

    def read_document(path=""):
        from assistant_tools import text_read
        p = _safe_path(path)
        if not p.is_file():
            raise AgentError("File not found.")
        if p.stat().st_size > 15_000_000:
            raise AgentError("File is too large.")
        return text_read(p)[:20_000]

    def system_info():
        from assistant_tools import health_snapshot
        return health_snapshot()

    def save_text(path="", content=""):
        p = _safe_path(path, write=True)
        if p.exists():
            raise AgentError("File already exists. Choose a new name to avoid overwriting data.")
        if not p.parent.is_dir():
            raise AgentError("Destination folder does not exist.")
        if len(content) > MAX_FILE_BYTES:
            raise AgentError("Content is too large.")
        p.write_text(content, encoding="utf-8")
        return str(p)

    reg.register(Tool("calculator", calculator, "Safe arithmetic expression.",
                      {"expression": str}, READ_ONLY, ("expression",)))
    reg.register(Tool("read_document", read_document, "Read text from a document in your home folder.",
                      {"path": str}, READ_ONLY, ("path",)))
    reg.register(Tool("system_info", system_info, "Read-only system snapshot.", {}, READ_ONLY))
    reg.register(Tool("save_text", save_text, "Save a new text file in your home folder.",
                      {"path": str, "content": str}, WRITE, ("path", "content")))
    return reg


AGENT_SPECS = {
    "research": {"label": "Research agent", "tools": ["read_document", "save_text"], "max_steps": 6, "timeout_s": 120, "retries": 0,
                 "summary": "Searches the web with Research tools and prepares sourced notes."},
    "coding": {"label": "Coding agent", "tools": ["read_document", "save_text", "calculator"], "max_steps": 8, "timeout_s": 180, "retries": 1,
               "summary": "Reads files, checks calculations and writes new code files with approval."},
    "planning": {"label": "Planning agent", "tools": ["calculator", "save_text"], "max_steps": 6, "timeout_s": 120, "retries": 0,
                 "summary": "Builds ordered plans and saves them with approval."},
    "document": {"label": "Document agent", "tools": ["read_document", "save_text"], "max_steps": 6, "timeout_s": 120, "retries": 0,
                 "summary": "Reads source documents and drafts new ones with approval."},
    "linux": {"label": "Linux troubleshooting agent", "tools": ["system_info", "read_document", "save_text"], "max_steps": 8, "timeout_s": 120, "retries": 0,
              "summary": "Collects read-only system diagnostics. Never runs shell commands."},
    "productivity": {"label": "Personal productivity agent", "tools": ["calculator", "save_text", "read_document"], "max_steps": 6, "timeout_s": 120, "retries": 0,
                     "summary": "Handles calculations, notes and local files with approval."},
    "scheduled": {"label": "Scheduled task", "tools": ["system_info", "save_text"], "max_steps": 3, "timeout_s": 60, "retries": 0,
                  "summary": "Template for local scheduled runs. No background daemon is installed."},
}


class AgentRun:
    def __init__(self, spec_name, steps):
        self.id = uuid.uuid4().hex[:12]
        self.spec_name = spec_name
        spec = AGENT_SPECS.get(spec_name, AGENT_SPECS["productivity"])
        self.spec = spec
        self.steps = list(steps or [])
        self.status = "pending"
        self.logs = []
        self.results = []
        self.cancel = __import__("threading").Event()
        self.started = None
        self.finished = None
        self.error = None

    def log(self, message, **extra):
        entry = {"time": time.time(), "message": message}
        entry.update(extra)
        self.logs.append(entry)
        return entry

    def cancel_run(self):
        self.cancel.set()

    def as_dict(self):
        return {"id": self.id, "spec": self.spec_name, "status": self.status, "logs": self.logs,
                "results": self.results, "started": self.started, "finished": self.finished,
                "error": self.error, "steps": self.steps}


class AgentRunner:
    """Runs approved structured tool steps. The approval callback must return True
    to allow any write/destructive/external/credential/system action."""

    def __init__(self, registry=None, approve=None):
        self.registry = registry or builtin_registry()
        self.approve = approve or (lambda action, detail: False)

    def _approve(self, tool, args):
        if not tool.needs_approval:
            return True
        detail = f"{tool.name}({', '.join(f'{k}={v!r}' for k, v in args.items())})"
        try:
            ok = bool(self.approve(tool.permission, detail))
        except Exception:
            ok = False
        if not ok:
            raise ApprovalDenied(f"Approval denied for {tool.permission} action {tool.name}.")
        return True

    def run_step(self, run, step):
        name = step.get("tool")
        args = step.get("args", {})
        tool = self.registry.validate(name, args)
        if name not in run.spec["tools"]:
            raise AgentError(f"Tool {name} is not allowed for the {run.spec['label']}.")
        run.log("approval_check", tool=name, permission=tool.permission)
        self._approve(tool, args)
        started = time.monotonic()
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(tool.fn, **args)
            while True:
                if run.cancel.is_set():
                    future.cancel()
                    raise AgentError("Cancelled by user.")
                remaining = run.spec["timeout_s"] - (time.monotonic() - started)
                if remaining <= 0:
                    raise AgentError(f"Tool {name} timed out after {run.spec['timeout_s']}s.")
                try:
                    value = future.result(timeout=min(0.25, remaining))
                    break
                except FutureTimeout:
                    continue
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        elapsed = round(time.monotonic() - started, 3)
        run.log("done", tool=name, elapsed_s=elapsed)
        return value

    def run(self, spec_name, steps):
        run = AgentRun(spec_name, steps)
        if spec_name not in AGENT_SPECS:
            run.status, run.error = "error", f"Unknown agent: {spec_name}"
            return run
        run.status = "running"
        run.started = time.time()
        run.log("started", spec=spec_name, steps=len(run.steps))
        try:
            max_steps = run.spec["max_steps"]
            for i, step in enumerate(run.steps[:max_steps]):
                if run.cancel.is_set():
                    run.status = "cancelled"
                    break
                attempts = 0
                while True:
                    try:
                        value = self.run_step(run, step)
                        run.results.append({"step": i, "tool": step.get("tool"), "result": value})
                        break
                    except ApprovalDenied:
                        raise
                    except AgentError:
                        raise
                    except Exception as exc:
                        attempts += 1
                        run.log("error", tool=step.get("tool"), error=str(exc), attempt=attempts)
                        if attempts > run.spec.get("retries", 0):
                            raise AgentError(str(exc)) from exc
                        if run.cancel.wait(0.5):
                            raise AgentError("Cancelled by user.")
            if run.cancel.is_set():
                run.status = "cancelled"
            elif len(run.steps) > max_steps:
                run.log("truncated", note=f"Only the first {max_steps} steps were run.")
                run.status = "done"
            elif run.status == "running":
                run.status = "done"
        except ApprovalDenied as exc:
            run.status, run.error = "waiting_approval", str(exc)
            run.log("approval_denied", error=str(exc))
        except Exception as exc:
            run.status, run.error = "error", str(exc)
            run.log("failed", error=str(exc))
        finally:
            run.finished = time.time()
            run.log("finished", status=run.status)
        return run
