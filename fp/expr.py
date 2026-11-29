"""受限的運算式與樣板語言。

情境、推薦規則、護欄的條件都寫成運算式存在設定裡，由業務在後台維護。
這裡只允許比較、布林、四則運算、取欄位與白名單函式，不能執行任意程式。
"""
import ast
import functools
import re


class ExprError(Exception):
    pass


_ALLOWED = (
    ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.USub,
    ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.Compare,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn,
    ast.Is, ast.IsNot, ast.IfExp, ast.Constant, ast.Name, ast.Load,
    ast.Attribute, ast.Subscript, ast.Call, ast.List, ast.Tuple, ast.keyword,
) + tuple(getattr(ast, n) for n in ("Index", "Num", "Str", "NameConstant") if hasattr(ast, n))
# Python 3.8 以前：a['x'] 的鍵包在 ast.Index 裡；3.7 的常數是 Num／Str／NameConstant（公司電腦可能是舊版 Python）
_INDEX = getattr(ast, "Index", None)
_OLD_CONST = tuple(getattr(ast, n) for n in ("Num", "Str", "NameConstant") if hasattr(ast, n))


def fmt_nt(v):
    try:
        return "NT$" + format(int(round(float(v))), ",")
    except (TypeError, ValueError):
        return ""


def fmt_md(v):
    try:
        _, m, d = str(v).split("-")
        return f"{int(m)}/{int(d)}"
    except ValueError:
        return str(v or "")


def fmt_wan(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    if v >= 10000:
        n = round(v / 10000, 1)
        return (format(int(n), ",") if n == int(n) else format(n, ",")) + " 萬"
    return fmt_nt(v)


def fmt_pct(v):
    try:
        return str(int(round(float(v) * 100)))
    except (TypeError, ValueError):
        return ""


FILTERS = {"nt": fmt_nt, "md": fmt_md, "wan": fmt_wan, "pct": fmt_pct,
           "int": lambda v: str(int(v)) if v is not None else "",
           "num": lambda v: format(int(v), ",") if v is not None else ""}

CARD_NAMES = {}  # 商品代號 → 對客簡稱，由資料連接器載入設定時更新


def fmt_card(v):
    return CARD_NAMES.get(str(v), str(v))


FILTERS["card"] = fmt_card

BASE_FUNCS = {"len": lambda v: len(v) if v is not None else 0, "min": min, "max": max,
              "round": round, "abs": abs, "int": int, "str": str,
              "nt": fmt_nt, "md": fmt_md, "wan": fmt_wan, "pct": fmt_pct}


@functools.lru_cache(maxsize=4096)  # 同一條規則會對很多客戶反覆計算，解析一次就好
def _parse(src):
    if not isinstance(src, str) or not src.strip():
        raise ExprError("運算式是空的")
    try:
        tree = ast.parse(src.strip(), mode="eval")
    except SyntaxError as e:
        raise ExprError(f"運算式語法錯誤：{src}（{e.msg}）")
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED):
            raise ExprError(f"運算式不允許使用 {type(node).__name__}：{src}")
        if isinstance(node, ast.Call) and not isinstance(node.func, ast.Name):
            raise ExprError(f"只能呼叫白名單函式：{src}")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise ExprError(f"不允許存取底線開頭的欄位：{src}")
    return tree


def validate(src, funcs=()):
    """只檢查能不能用，不執行。設定存檔前呼叫。"""
    tree = _parse(src)
    known = set(BASE_FUNCS) | set(funcs)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.func.id not in known:
            raise ExprError(f"未知的函式 {node.func.id}：{src}")
    return True


def evaluate(src, env, funcs=None):
    tree = _parse(src)
    fs = dict(BASE_FUNCS)
    if funcs:
        fs.update(funcs)
    try:
        return _ev(tree.body, env, fs)
    except ExprError:
        raise
    except (TypeError, ValueError, ZeroDivisionError, KeyError, IndexError):
        return None


def _ev(n, env, fs):
    if isinstance(n, ast.Constant):
        return n.value
    if _INDEX is not None and isinstance(n, _INDEX):
        return _ev(n.value, env, fs)
    if _OLD_CONST and isinstance(n, _OLD_CONST):
        return getattr(n, "n", getattr(n, "s", getattr(n, "value", None)))
    if isinstance(n, ast.Name):
        return env.get(n.id)
    if isinstance(n, ast.Attribute):
        v = _ev(n.value, env, fs)
        return v.get(n.attr) if isinstance(v, dict) else None
    if isinstance(n, ast.Subscript):
        v, k = _ev(n.value, env, fs), _ev(n.slice, env, fs)
        if isinstance(v, dict):
            return v.get(k)
        if isinstance(v, (list, tuple, str)) and isinstance(k, int) and -len(v) <= k < len(v):
            return v[k]
        return None
    if isinstance(n, (ast.List, ast.Tuple)):
        return [_ev(e, env, fs) for e in n.elts]
    if isinstance(n, ast.BoolOp):
        if isinstance(n.op, ast.And):
            v = True
            for e in n.values:
                v = _ev(e, env, fs)
                if not v:
                    return v
            return v
        v = False
        for e in n.values:
            v = _ev(e, env, fs)
            if v:
                return v
        return v
    if isinstance(n, ast.UnaryOp):
        v = _ev(n.operand, env, fs)
        return (not v) if isinstance(n.op, ast.Not) else -v
    if isinstance(n, ast.IfExp):
        return _ev(n.body, env, fs) if _ev(n.test, env, fs) else _ev(n.orelse, env, fs)
    if isinstance(n, ast.BinOp):
        a, b = _ev(n.left, env, fs), _ev(n.right, env, fs)
        if isinstance(n.op, ast.Add):
            if isinstance(a, str) or isinstance(b, str):
                return ("" if a is None else str(a)) + ("" if b is None else str(b))
            return a + b
        if isinstance(n.op, ast.Sub):
            return a - b
        if isinstance(n.op, ast.Mult):
            return a * b
        if isinstance(n.op, ast.Div):
            return a / b
        return a % b
    if isinstance(n, ast.Compare):
        left = _ev(n.left, env, fs)
        for op, comp in zip(n.ops, n.comparators):
            right = _ev(comp, env, fs)
            if not _cmp(op, left, right):
                return False
            left = right
        return True
    if isinstance(n, ast.Call):
        f = fs.get(n.func.id)
        if f is None:
            raise ExprError(f"未知的函式 {n.func.id}")
        return f(*[_ev(a, env, fs) for a in n.args], **{k.arg: _ev(k.value, env, fs) for k in n.keywords})
    raise ExprError(f"不支援的運算式節點 {type(n).__name__}")


def _cmp(op, a, b):
    if isinstance(op, ast.Eq):
        return a == b
    if isinstance(op, ast.NotEq):
        return a != b
    if isinstance(op, ast.Is):
        return a is b
    if isinstance(op, ast.IsNot):
        return a is not b
    if isinstance(op, ast.In):
        return b is not None and a in b
    if isinstance(op, ast.NotIn):
        return b is None or a not in b
    if a is None or b is None:
        return False
    if isinstance(op, ast.Lt):
        return a < b
    if isinstance(op, ast.LtE):
        return a <= b
    if isinstance(op, ast.Gt):
        return a > b
    return a >= b


_SLOT = re.compile(r"\{([^{}]+)\}")


def render(tpl, env, funcs=None):
    """把 {運算式} 或 {運算式|濾鏡} 換成值。"""
    def sub(m):
        body, flt = m.group(1), None
        if "|" in body:
            body, flt = body.rsplit("|", 1)
            flt = flt.strip()
        v = evaluate(body, env, funcs)
        if flt:
            if flt not in FILTERS:
                raise ExprError(f"未知的濾鏡 {flt}")
            return FILTERS[flt](v)
        if v is None:
            return ""
        if isinstance(v, float) and v == int(v):
            v = int(v)
        return str(v)
    return _SLOT.sub(sub, tpl or "")


def validate_template(tpl, funcs=()):
    for m in _SLOT.finditer(tpl or ""):
        body = m.group(1)
        if "|" in body:
            body, flt = body.rsplit("|", 1)
            if flt.strip() not in FILTERS:
                raise ExprError(f"未知的濾鏡 {flt.strip()}")
        validate(body, funcs)
    return True
