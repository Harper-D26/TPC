"""Compile E03's saved clauses with the official DSL allowlist."""
import ast
from collections import Counter
from copy import deepcopy
import json
import re

from chinatravel.symbol_verification.concept_func import func_dict
from chinatravel.symbol_verification.dsl import DEFAULT_DSL_BUILTINS, DslValidationError, validate_dsl_code
from chinatravel.symbol_verification.hard_constraint import _normalize_legacy_hard_logic_py


def assignment_name(node):
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
        return node.targets[0].id
    return None


def same_statement(node, source):
    return ast.dump(node) == ast.dump(ast.parse(source).body[0])


def catalog_literal(source, line_number, catalog_names):
    """Repair a set element only when the public catalog supplies an exact, unique literal."""
    lines = source.splitlines(keepends=True)
    line = lines[line_number - 1]
    candidates = set()
    for name in catalog_names:
        if "'" + name not in line:
            continue
        pattern = r"(?P<prefix>[{,]\s*)'" + re.escape(name) + r"'?(?=\s*[,}])"
        replacement = json.dumps(name, ensure_ascii=False)
        fixed, count = re.subn(pattern, lambda match: match["prefix"] + replacement, line)
        if count != 1:
            continue
        candidate = "".join(lines[:line_number - 1] + [fixed] + lines[line_number:])
        try:
            ast.parse(candidate)
        except SyntaxError:
            continue
        candidates.add(candidate)
    return candidates.pop() if len(candidates) == 1 else source


def clock_value(node):
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in {"activity_start_time", "activity_end_time"}
            and len(node.args) == 1 and not node.keywords)


class ClockLowering(ast.NodeTransformer):
    """Lower the clock idioms whose input is a canonical itinerary HH:MM field."""

    def __init__(self, tree):
        stores = Counter(node.id for node in ast.walk(tree)
                         if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store))
        self.clocks = {name for node in ast.walk(tree)
                       if (name := assignment_name(node)) and stores[name] == 1 and clock_value(node.value)}
        self.repairs = []

    def visit_Call(self, node):
        self.generic_visit(node)
        match node:
            case ast.Call(func=ast.Attribute(value=ast.Name(id=name), attr="split"),
                          args=[ast.Constant(value=":")], keywords=[]) if name in self.clocks:
                self.repairs.append("clock_split_to_slices")
                return ast.parse(f"[{name}[:2], {name}[3:]]", mode="eval").body
        return node

    def visit_If(self, node):
        self.generic_visit(node)
        # Match the entire colon scan and ValueError handler, rather than permitting
        # arbitrary while/try blocks. The cursor and offset are both 2 on HH:MM.
        if len(node.body) != 5:
            return node
        clock_assignment, offset_assignment, cursor_assignment, scan, guard = node.body
        clock = assignment_name(clock_assignment)
        offset = assignment_name(offset_assignment)
        cursor = assignment_name(cursor_assignment)
        if clock not in self.clocks or not offset or not cursor or len({clock, offset, cursor}) != 3:
            return node
        if not same_statement(offset_assignment, f"{offset} = -1") or not same_statement(cursor_assignment, f"{cursor} = 0"):
            return node
        if not same_statement(scan, f"""while {cursor} < len({clock}):
    if {clock}[{cursor}] == ':':
        {offset} = {cursor}
        break
    {cursor} += 1
"""):
            return node
        if not isinstance(guard, ast.If) or guard.orelse or len(guard.body) != 3:
            return node
        if ast.dump(guard.test) != ast.dump(ast.parse(f"{offset} != -1", mode="eval").body):
            return node
        hour_text, minute_text, attempt = guard.body
        hour_text_name, minute_text_name = assignment_name(hour_text), assignment_name(minute_text)
        if not hour_text_name or not minute_text_name:
            return node
        if (not same_statement(hour_text, f"{hour_text_name} = {clock}[:{offset}]")
                or not same_statement(minute_text, f"{minute_text_name} = {clock}[{offset}+1:]")):
            return node
        if not isinstance(attempt, ast.Try) or attempt.orelse or attempt.finalbody or len(attempt.body) != 5:
            return node
        match attempt.handlers:
            case [ast.ExceptHandler(type=ast.Name(id="ValueError"), name=None, body=[ast.Pass()])]:
                pass
            case _:
                return node
        hour, minute, total, threshold = map(assignment_name, attempt.body[:4])
        if not all((hour, minute, total, threshold)):
            return node
        if (not same_statement(attempt.body[0], f"{hour} = int({hour_text_name})")
                or not same_statement(attempt.body[1], f"{minute} = int({minute_text_name})")
                or not same_statement(attempt.body[2], f"{total} = {hour} * 60 + {minute}")):
            return node
        if any(not isinstance(part, (ast.BinOp, ast.Add, ast.Mult, ast.Constant))
               or isinstance(part, ast.Constant) and type(part.value) is not int
               for part in ast.walk(attempt.body[3].value)):
            return node
        match attempt.body[4]:
            case ast.If(test=ast.Compare(left=ast.Name(id=left), ops=[op], comparators=[ast.Name(id=right)]),
                        body=[ast.Assign(targets=[ast.Name()], value=ast.Constant(value=True))], orelse=[]) \
                    if left == total and right == threshold and isinstance(op, (ast.GtE, ast.Gt, ast.Lt, ast.LtE)):
                pass
            case _:
                return node
        if len({clock, offset, cursor, hour_text_name, minute_text_name, hour, minute, total, threshold}) != 9:
            return node
        node.body[3:4] = ast.parse(f"{offset} = 2\n{cursor} = 2").body
        guard.body[2:3] = attempt.body
        self.repairs.append("bounded_clock_scan_to_fixed_offsets")
        return node


def official_compile(program):
    normalized = _normalize_legacy_hard_logic_py(program)
    tree = validate_dsl_code(normalized, allowed_names=set(func_dict) | {"plan"})
    if not any(isinstance(node, ast.Name) and node.id == "result" and isinstance(node.ctx, ast.Store)
               for node in ast.walk(tree)):
        raise DslValidationError("Clause never assigns result")
    return compile(tree, "<e03-dsl>", "exec")


def compile_clause(source, names):
    if not isinstance(source, str):
        raise DslValidationError("Clause source must be a string")
    program = source
    repairs = []
    try:
        return program, official_compile(program), repairs
    except (SyntaxError, DslValidationError):
        pass
    program = _normalize_legacy_hard_logic_py(program)
    try:
        tree = ast.parse(program)
    except SyntaxError as error:
        if "unterminated string literal" not in error.msg or error.lineno is None:
            raise
        fixed = catalog_literal(program, error.lineno, names())
        if fixed == program:
            raise
        program = fixed
        repairs.append("catalog_literal_quoting")
        tree = ast.parse(program)
    lowering = ClockLowering(tree)
    tree = lowering.visit(tree)
    if lowering.repairs:
        program = ast.unparse(ast.fix_missing_locations(tree))
        repairs.extend(lowering.repairs)
    return program, official_compile(program), repairs


class CompiledClauses:
    """Keep one audit row per source clause, including clauses that cannot compile."""

    def __init__(self, translation, names):
        self.rows = []
        self.programs = []
        self.codes = []
        self.errors = Counter()
        self.translation_error = translation.get("error")
        clauses = translation.get("hard_logic_py")
        if not isinstance(clauses, list) or not clauses:
            self.translation_error = self.translation_error or "No saved hard logic clauses"
            return
        for index, source in enumerate(clauses):
            row = dict(index=index, source=source, program=None, repairs=[], error=None)
            try:
                program, code, repairs = compile_clause(source, names)
            except (SyntaxError, ValueError) as error:
                row["error"] = f"{type(error).__name__}: {error}"
                code = None
            else:
                row.update(program=program, repairs=repairs)
                self.programs.append(program)
            self.rows.append(row)
            self.codes.append(code)

    @property
    def ready(self):
        return not self.translation_error and bool(self.rows) and all(code is not None for code in self.codes)

    def evaluate(self, plan, *, protect_plan=False):
        results = []
        for index, code in enumerate(self.codes):
            if code is None:
                results.append(None)
                continue
            # Reranking owns its temporary plan. Final checks isolate each clause
            # from the candidate that may be written to disk.
            namespace = dict(func_dict, plan=deepcopy(plan) if protect_plan else plan)
            try:
                exec(code, {"__builtins__": DEFAULT_DSL_BUILTINS}, namespace)
                value = bool(namespace.get("result", False))
            except Exception as error:
                self.errors[(index, type(error).__name__)] += 1
                value = False
            results.append(value)
        return results
