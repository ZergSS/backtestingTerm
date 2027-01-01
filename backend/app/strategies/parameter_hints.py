"""Static, advisory numeric parameter discovery. User code is never executed."""
import ast
from decimal import Decimal
from app.strategies.optimization import PythonParameterAxis


def revision_summary(payload):
    base=payload["definition"] if payload["kind"]=="visual" else payload
    origin=payload.get("research_origin") or {}
    return {"name":base["name"],"kind":payload["kind"],"signal_timeframe":base["signal_timeframe"],
            "parameters":base.get("parameters",{}),"engine":base.get("engine"),
            "source_revision":origin.get("source_revision")}


def numeric_hints(payload):
    if payload["kind"]!="python":
        return []
    hints={}
    def add(name,value,kind,source):
        try:
            axis=PythonParameterAxis(field=name,value_type=kind,values=(value,))
        except (ValueError,TypeError):
            return
        hints[name]={"name":name,"value":str(axis.values[0]),"value_type":kind,"source":source}
    # Published projects have only an immutable import wrapper, not source.
    if not payload.get("project_snapshot"):
        def literal(node):
            sign=1
            if isinstance(node,ast.UnaryOp) and isinstance(node.op,(ast.USub,ast.UAdd)):
                sign=-1 if isinstance(node.op,ast.USub) else 1
                node=node.operand
            if isinstance(node,ast.Constant) and type(node.value) in (int,float):
                kind="int" if type(node.value) is int else "float"
                return str(sign*node.value),kind
            return None
        try:
            tree=ast.parse(payload["source"])
            for cls in (node for node in tree.body if isinstance(node,ast.ClassDef)):
                for item in cls.body:
                    if isinstance(item,ast.FunctionDef) and item.name=="__init__":
                        args=item.args
                        pairs=list(zip((args.posonlyargs+args.args)[-len(args.defaults):],args.defaults)) if args.defaults else []
                        pairs.extend(zip(args.kwonlyargs,args.kw_defaults))
                        for arg,default in pairs:
                            if (number:=literal(default)) is not None:
                                add(arg.arg,*number,"literal_default")
        except (SyntaxError,ValueError,RecursionError):
            pass
    for name,param in payload.get("parameters",{}).items():
        add(name,param["value"],param["value_type"],"saved")
    return list(hints.values())[:64]
